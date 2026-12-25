/* page.js: the part that runs inside a web page (the extension's own isolated world, in every frame).
 *
 * The side panel puts it there when it needs it and calls __aiSuitePage.call(name, args). It
 *   - describes what is on the screen as short lines a local model can read, each control numbered
 *   - finds a control again by its number, scrolls to it and says where to click
 *   - fills fields, picks options, scrolls, finds words
 *   - lets the person point at things: hover, click, or drag a box
 *   - draws what the person sees while the model works (frame, pointer, outline)
 * It never decides whether something may be done: the panel does that before it calls.
 */
(() => {
  'use strict';
  if (globalThis.__aiSuitePage) return;

  const TOP = window === window.top;
  // Every document gets its own id. A number the model saw belongs to one document: after the page
  // moved on, the same number could be something else, so the panel sends this id back with it.
  const DOC = Array.from(crypto.getRandomValues(new Uint8Array(6)), (b) => b.toString(16).padStart(2, '0')).join('');

  let base = 0;                       // the panel gives each frame its own range of numbers
  let counter = 0;
  const idOf = new WeakMap();
  const byId = new Map();

  function refOf(el) {
    let n = idOf.get(el);
    if (!n) { n = ++counter; idOf.set(el, n); byId.set(n, new WeakRef(el)); }
    return base + n;
  }
  function elOf(ref) {
    const w = byId.get(Number(ref) - base);
    const el = w && w.deref();
    return el && el.isConnected ? el : null;
  }

  const clean = (s) => String(s || '').replace(/[\u200b-\u200f\u202a-\u202e\u2060\ufeff]/g, '').replace(/\s+/g, ' ').trim();
  const cut = (s, n) => (s.length > n ? s.slice(0, n - 1).trimEnd() + '…' : s);
  const sleep = (ms) => new Promise((r) => setTimeout(r, ms));

  // ---------------------------------------------------------------- what an element is
  const CONTROL_ROLES = new Set(['button', 'link', 'checkbox', 'radio', 'switch', 'tab', 'menuitem', 'menuitemcheckbox',
    'menuitemradio', 'option', 'combobox', 'textbox', 'searchbox', 'slider', 'spinbutton', 'treeitem', 'gridcell']);
  const CONTROL_SEL = 'a[href],button,input:not([type=hidden]),select,textarea,summary,[contenteditable=""],[contenteditable=true],' +
    [...CONTROL_ROLES].filter((r) => r !== 'gridcell').map((r) => `[role=${r}]`).join(',');
  const TICKS = new Set(['checkbox', 'switch', 'menuitemcheckbox', 'radio', 'menuitemradio']);
  const FILLS = new Set(['textbox', 'combobox', 'spinbutton', 'dropdown']);
  const SKIP = new Set(['script', 'style', 'noscript', 'template', 'head', 'meta', 'link', 'object', 'embed', 'datalist', 'source', 'track']);
  const TEXT_INPUT = new Set(['text', 'search', 'email', 'url', 'tel', 'number', 'password', 'date', 'time', 'datetime-local', 'month', 'week', 'color', '']);

  const shadowOf = (el) => {
    try { return (globalThis.chrome?.dom?.openOrClosedShadowRoot?.(el)) || el.shadowRoot || null; } catch { return el.shadowRoot || null; }
  };

  function roleOf(el) {
    const given = (el.getAttribute('role') || '').trim().split(/\s+/)[0].toLowerCase();
    const tag = el.localName;
    if (tag === 'select') return 'dropdown';
    if (tag === 'textarea') return 'textbox';
    if (tag === 'input') {
      const t = (el.type || 'text').toLowerCase();
      if (t === 'hidden') return null;
      if (['button', 'submit', 'reset', 'image'].includes(t)) return 'button';
      if (t === 'checkbox') return given === 'switch' ? 'switch' : 'checkbox';
      if (t === 'radio') return 'radio';
      if (t === 'range') return 'slider';
      if (t === 'file') return 'file chooser';
      return 'textbox';
    }
    if (given === 'gridcell') return el.tabIndex >= 0 && !el.querySelector(CONTROL_SEL) ? 'gridcell' : null;
    if (CONTROL_ROLES.has(given)) return given === 'searchbox' ? 'textbox' : given;
    if ((tag === 'a' || tag === 'area') && el.hasAttribute('href')) return 'link';
    if (tag === 'button' || tag === 'summary') return 'button';
    if (el.isContentEditable && !(el.parentElement && el.parentElement.isContentEditable)) return 'textbox';
    return null;
  }

  function textIn(el, max = 200) {
    // innerText respects what is shown; it is empty for things drawn off screen, so fall back.
    const t = clean(el.innerText !== undefined ? el.innerText : el.textContent);
    return cut(t || '', max);
  }

  // A <label> around a list or field holds that field's own words too: leave those out.
  function labelWords(l) {
    if (!l.querySelector('select,textarea,button')) return l.innerText;
    const c = l.cloneNode(true);
    for (const e of c.querySelectorAll('select,textarea,button,script,style')) e.remove();
    return c.textContent;
  }
  function labelText(el) {
    const own = el.getAttribute('aria-label');
    if (clean(own)) return clean(own);
    const by = el.getAttribute('aria-labelledby');
    if (by) {
      const root = el.getRootNode();
      const t = clean(by.split(/\s+/).map((id) => { const e = root.getElementById ? root.getElementById(id) : null; return e ? e.innerText || e.textContent : ''; }).join(' '));
      if (t) return t;
    }
    if (el.labels && el.labels.length) {
      const t = clean([...el.labels].map(labelWords).join(' '));
      if (t) return t;
    }
    return '';
  }

  function nameOf(el, max = 110) {
    const tag = el.localName;
    let t = labelText(el);
    if (!t && tag === 'input' && ['button', 'submit', 'reset'].includes(el.type)) t = clean(el.value) || (el.type === 'submit' ? 'Submit' : '');
    if (!t && (tag === 'img' || (tag === 'input' && el.type === 'image'))) t = clean(el.alt);
    if (!t && !['input', 'select', 'textarea'].includes(tag) && !el.isContentEditable) t = textIn(el, 400);
    if (!t) {
      const pic = el.querySelector ? el.querySelector('img[alt]:not([alt=""]),svg title,[aria-label],[title]') : null;
      if (pic) t = clean(pic.getAttribute('alt') || pic.getAttribute('aria-label') || pic.getAttribute('title') || pic.textContent);
    }
    if (!t) t = clean(el.getAttribute('placeholder') || el.getAttribute('data-placeholder') || el.getAttribute('aria-placeholder') || el.getAttribute('title'));
    if (!t && (tag === 'input' || tag === 'textarea' || tag === 'select')) t = clean((el.name || el.id || '').replace(/[_\-.[\]]+/g, ' '));
    if (!t && tag === 'a') {
      try { const u = new URL(el.href); t = decodeURIComponent(u.pathname.split('/').filter(Boolean).pop() || u.host); } catch { /* no name */ }
    }
    return cut(t, max);
  }

  // Fields the model may never read or fill: passwords, card numbers, one-time codes, ID numbers.
  function secretOf(el) {
    if (!el || el.localName !== 'input') return '';
    const type = (el.type || '').toLowerCase();
    if (type === 'password') return 'a password';
    if (!TEXT_INPUT.has(type)) return '';
    const ac = (el.getAttribute('autocomplete') || '').toLowerCase();
    if (/\b(current|new)-password\b/.test(ac)) return 'a password';
    if (/\bone-time-code\b/.test(ac)) return 'a sign-in code';
    if (/\bcc-(number|csc|exp|exp-month|exp-year)\b/.test(ac)) return 'a card number';
    const about = `${el.name || ''} ${el.id || ''} ${labelText(el)} ${el.placeholder || ''}`.toLowerCase().replace(/[_\-]+/g, ' ');
    if (/\b(card ?number|cardnumber|ccnum(ber)?|cvv2?|cvc2?|csc|security code)\b/.test(about)) return 'a card number';
    if (/\b(ssn|social security|passport (no|number)|iban|routing number|account number)\b/.test(about)) return 'an ID or account number';
    if (/\b(otp|2fa|one ?time (pass)?code|verification code|authenticator code)\b/.test(about)) return 'a sign-in code';
    return '';
  }

  // Styled boxes are often hidden, with only their label on the page: that is what's seen and clicked then.
  const boxOf = (el) => (el.getClientRects().length || !el.labels ? el : [...el.labels].find((l) => l.getClientRects().length) || el);

  const isDisabled = (el) => el.disabled === true || el.getAttribute('aria-disabled') === 'true';

  function stateOf(el) {
    if (el.localName === 'input') return el.indeterminate ? 'mixed' : el.checked ? 'on' : 'off';
    const a = el.getAttribute('aria-checked');
    return a === 'true' ? 'on' : a === 'mixed' ? 'mixed' : 'off';
  }

  // What a box's number stood for when the model was last told. Long lists use the same row again for
  // something else once it's scrolled away, and then the number may not be used any more.
  let inBold = new Set();               // boxes whose row is in bold while others' aren't: mostly what's new or unread
  const told = new WeakMap();
  const boxWords = (el) => { const name = nameOf(el, 140); return name + '\n' + rowWords(el, rowBox(el, TICK_SEL), name); };

  function describe(el, role) {
    const bits = [];
    const tag = el.localName;
    const name = nameOf(el);
    if (TICKS.has(role)) told.set(el, boxWords(el));
    if (role === 'dropdown') {
      const now = el.selectedOptions && el.selectedOptions[0] ? clean(el.selectedOptions[0].text) : '';
      if (now) bits.push(`now: "${cut(now, 50)}"`);
      const opts = [...el.options].map((o) => clean(o.text)).filter(Boolean);
      if (opts.length) bits.push(`options: ${opts.slice(0, 14).map((o) => cut(o, 32)).join(' | ')}${opts.length > 14 ? ` | …${opts.length - 14} more` : ''}`);
    } else if (role === 'textbox' || role === 'combobox' || role === 'spinbutton') {
      const secret = secretOf(el);
      const v = secret ? (el.value ? 'filled in' : 'empty') : clean(el.value !== undefined && tag !== 'button' ? el.value : (el.isContentEditable ? el.innerText : ''));
      if (secret) bits.push(`${secret}: only the user fills this, ${v}`);
      else if (v) bits.push(`has: "${cut(v, 120)}"`);
      else if (role === 'textbox') bits.push('empty');
      if (tag === 'input' && ['date', 'time', 'datetime-local', 'month', 'week', 'number'].includes(el.type)) bits.push(el.type === 'date' ? 'date, like 2027-03-25' : el.type);
    } else if (role === 'slider') {
      bits.push(`now: ${el.value ?? el.getAttribute('aria-valuenow') ?? '?'}`);
    }
    if (role === 'checkbox' || role === 'radio' || role === 'switch' || role.startsWith('menuitemc') || role.startsWith('menuitemr')) {
      bits.push(stateOf(el) === 'mixed' ? 'partly on' : stateOf(el));
    }
    if (inBold.has(el)) bits.push('its row is in bold');
    if (el.getAttribute('aria-selected') === 'true' || el.getAttribute('aria-current') === 'page') bits.push('selected');
    if (el.getAttribute('aria-pressed') === 'true') bits.push('pressed');
    const ex = el.getAttribute('aria-expanded');
    if (ex === 'true') bits.push('open'); else if (ex === 'false') bits.push('closed');
    if (el.required || el.getAttribute('aria-required') === 'true') bits.push('required');
    if (isDisabled(el)) bits.push('disabled');
    if (el.getAttribute('aria-invalid') === 'true') bits.push('has an error');
    const active = el.getRootNode().activeElement;
    if (active === el && role === 'textbox') bits.push('typing here');
    return `[${refOf(el)}] ${role}${name ? ` "${name}"` : ''}${bits.length ? ` (${bits.join(', ')})` : ''}`;
  }

  // ---------------------------------------------------------------- can it be reached with the mouse?
  function deepFrom(x, y) {
    let e = document.elementFromPoint(x, y);
    while (e) {
      const sr = shadowOf(e);
      if (!sr || e === ui.host) break;
      const inner = sr.elementFromPoint(x, y);
      if (!inner || inner === e) break;
      e = inner;
    }
    return e;
  }
  const up = (n) => n.assignedSlot || n.parentNode || n.host || null;
  function within(outer, inner) {
    for (let n = inner; n; n = up(n)) if (n === outer) return true;
    return false;
  }
  function belongs(el, hit) {
    if (!hit) return false;
    if (within(el, hit)) return true;
    // (a link in the label, "I agree to the terms", opens the terms: it doesn't tick the box)
    if (el.labels) for (const l of el.labels) if (within(l, hit) && !(hit.closest && l.contains(hit.closest('a[href],button')))) return true;
    return false;
  }
  function hitPoint(el) {
    const rects = [...el.getClientRects()].filter((r) => r.width > 1 && r.height > 1);
    if (el.labels) for (const l of el.labels) rects.push(...[...l.getClientRects()].filter((r) => r.width > 1 && r.height > 1));
    for (const r of rects.slice(0, 5)) {
      const l = Math.max(r.left, 0), t = Math.max(r.top, 0);
      const w = Math.min(r.right, innerWidth) - l, h = Math.min(r.bottom, innerHeight) - t;
      if (w <= 1 || h <= 1) continue;
      for (const [fx, fy] of [[.5, .5], [.25, .5], [.75, .5], [.5, .25], [.5, .75], [.1, .15], [.9, .85]]) {
        const x = l + w * fx, y = t + h * fy;
        if (belongs(el, deepFrom(x, y))) return { x, y };
      }
    }
    return null;
  }

  // ---------------------------------------------------------------- the page as lines
  /* scope "screen": what can be seen now. "page": all of it. controls=false leaves out the numbered
   * controls (for reading). A link or button inside a sentence or a row stays in it, so it's clear what it
   * belongs to; everything else gets a line of its own.
   * Returns {lines:[{k:'ctl'|'text', t, parts?}], behind, above, below}. */
  function collect({ scope = 'screen', controls = true, root = document.body, area = null } = {}) {
    const lines = [];
    let buf = '', parts = [], lead = '', nodes = 0, behind = 0, above = 0, below = 0, last = '';
    const win = area || { left: 0, top: 0, right: innerWidth, bottom: innerHeight };
    const inView = (r) => r.bottom > win.top && r.top < win.bottom && r.right > win.left && r.left < win.right;
    const seen = new Set();

    const push = (k, t, more) => {
      if (k === 'text' || more) { t = lead + t; if (more) more[0] = { ...more[0], t: lead + more[0].t }; lead = ''; } else if (lead && !/^#/.test(lead)) lead = '';
      const same = k === 'ctl' ? t.replace(/\[\d+\] /g, '') : t;
      if (same === last) return;
      last = same;
      lines.push(more ? { k, t, parts: more } : { k, t });
    };
    // Cell marks only between things, never at the ends.
    const tidy = (t) => t.replace(/(\| ?){2,}/g, '| ').replace(/^\| ?/, '').replace(/ ?\|$/, '').trim();
    const flush = () => {
      if (parts.length) {
        const all = [...parts, { t: clean(buf) }].filter((p) => p.t && (p.c || p.t !== '|'));
        parts = []; buf = '';
        push('ctl', tidy(all.map((p) => p.t).join(' ')), all);
        return;
      }
      const t = tidy(clean(buf)); buf = '';
      if (t) push('text', cut(t, scope === 'screen' ? 700 : 4000));
    };

    function kids(node, s) {
      const sr = shadowOf(node);
      const list = sr ? sr.childNodes : (node.localName === 'slot' && node.assignedNodes({ flatten: true }).length ? node.assignedNodes({ flatten: true }) : node.childNodes);
      for (const c of list) visit(c, s);
    }

    function visit(node, s) {
      if (++nodes > 30000) return;
      if (node.nodeType === 3) { if (!s.only && !s.mute) buf += node.data; return; }
      if (node.nodeType !== 1 || SKIP.has(node.localName) || node === ui.host || seen.has(node)) return;
      seen.add(node);
      const cs = getComputedStyle(node);
      if (cs.display === 'none') return;
      const tag = node.localName;
      const inputish = tag === 'input' || tag === 'select' || tag === 'textarea';
      if (Number(cs.opacity) < 0.05 && !inputish) return;
      if (node.getAttribute('aria-hidden') === 'true' && !node.querySelector(CONTROL_SEL) && !node.matches(CONTROL_SEL)) {
        if (tag === 'svg' || !clean(node.textContent)) return;
      }
      const r = node.getBoundingClientRect();
      if (scope === 'screen' && cs.display !== 'contents' && r.width > 0 && r.height > 0 && !inView(r)) {
        const n = (node.matches(CONTROL_SEL) ? 1 : 0) + node.querySelectorAll(CONTROL_SEL).length;
        if (r.bottom <= win.top) above += n; else if (r.top >= win.bottom) below += n;
        return;
      }
      const mute = cs.visibility !== 'visible';
      if (tag === 'label' && controls && !mute && node.control && TICKS.has(roleOf(node.control)) && getComputedStyle(node.control).display === 'none') {
        if (scope === 'screen' && !hitPoint(node.control)) { behind++; return; }
        flush();
        push('ctl', describe(node.control, roleOf(node.control)));
        kids(node, { ...s, only: true });      // a link in the label is still a link
        return;
      }
      const block = !(cs.display.startsWith('inline') || cs.display === 'contents');

      let role = controls || !inputish ? roleOf(node) : null;
      const pointer = cs.cursor === 'pointer';
      if (!role && !mute && controls && tag !== 'label' && tag !== 'svg' && node.namespaceURI !== 'http://www.w3.org/2000/svg'
          && (node.hasAttribute('onclick') || (pointer && !s.pointer) || (pointer && node.hasAttribute('tabindex')))) role = 'clickable';
      if (role === 'clickable' && (r.width * r.height > innerWidth * innerHeight * 0.55 || r.width < 6 || r.height < 6)) role = null;
      if (role && mute) role = null;
      if (role && inputish && r.width < 2 && !(node.labels && node.labels.length)) role = null;

      if (role && controls) {
        if (scope === 'screen' && !hitPoint(node)) { behind++; return; }
        if ((role === 'link' || role === 'button') && !block && parts.length < 40) {
          parts.push({ t: clean(buf) }, { t: describe(node, role), c: true }); buf = '';
        } else {
          flush();
          push('ctl', describe(node, role));
        }
        if (!inputish && (node.querySelector(CONTROL_SEL) || shadowOf(node))) kids(node, { ...s, only: true, pointer: true });
        return;
      }
      if (role && !controls) {               // reading: a link or button is just its words
        if (inputish) return;
        kids(node, { ...s, mute });
        return;
      }

      if (tag === 'br') { buf += '\n'; return; }
      if (tag === 'img') { const alt = clean(node.alt); if (!s.only && alt && r.width > 40 && r.height > 40) buf += ` (picture: ${cut(alt, 100)}) `; return; }
      if (tag === 'svg' || tag === 'canvas') return;
      if (tag === 'iframe') return;          // frames are read on their own
      const next = { ...s, pointer: s.pointer || pointer, mute, only: s.only || (controls && tag === 'label' && !!node.control && !mute) };
      const head = /^h[1-6]$/.test(tag) || node.getAttribute('role') === 'heading';
      if (tag === 'td' || tag === 'th') { kids(node, next); if (!s.only) buf += ' | '; return; }
      if (block || tag === 'li' || tag === 'tr' || head) {
        flush();
        if (head) lead = '# '; else if (tag === 'li') lead = '- ';
        kids(node, next);
        flush();
        lead = '';
      } else kids(node, next);
    }

    if (root) visit(root, { pointer: false, only: false, mute: false });
    flush();
    if (scope === 'screen' && root === document.body) {
      // Dialogs can hang off a container that is itself out of view.
      for (const d of document.querySelectorAll('dialog[open],[role=dialog],[role=alertdialog],[aria-modal=true]')) {
        if (!seen.has(d) && inView(d.getBoundingClientRect())) visit(d, { pointer: false, only: false, mute: false });
      }
      flush();
    }
    return { lines, behind, above, below };
  }

  function fit(lines, max) {
    const size = (ls) => ls.reduce((n, l) => n + l.t.length + 1, 0);
    let out = lines;
    for (const width of [260, 130, 70]) {
      if (size(out) <= max) return { text: out.map((l) => l.t).join('\n'), left: 0 };
      out = out.map((l) => {
        if (l.k === 'text') return { k: l.k, t: cut(l.t, width) };
        if (!l.parts) return l;
        const parts = l.parts.map((p) => (p.c ? p : { t: cut(p.t, width) }));
        return { k: l.k, parts, t: parts.map((p) => p.t).join(' ') };
      });
    }
    if (size(out) > max) {                    // still too long: words go before controls do
      const words = out.filter((l) => l.k === 'text' && !l.t.startsWith('#'));
      let over = size(out) - max;
      const drop = new Set();
      for (let i = words.length - 1; i >= 0 && over > 0; i--) { drop.add(words[i]); over -= words[i].t.length + 1; }
      out = out.filter((l) => !drop.has(l));
    }
    let left = 0, n = 0;
    const kept = [];
    for (const l of out) { if (n + l.t.length + 1 > max) { left++; continue; } kept.push(l); n += l.t.length + 1; }
    return { text: kept.map((l) => l.t).join('\n'), left };
  }

  function scroller() {
    // The thing that scrolls the page: the document, or on app-like sites the biggest box that does.
    const doc = document.scrollingElement || document.documentElement;
    if (doc.scrollHeight > innerHeight + 40 && getComputedStyle(doc).overflowY !== 'hidden') return doc;
    let best = null, size = 0;
    const seen = new Set();
    for (const [fx, fy] of [[.5, .5], [.5, .25], [.5, .8], [.2, .5], [.8, .5], [.35, .6], [.65, .4]]) {
      for (let e = deepFrom(innerWidth * fx, innerHeight * fy); e; e = up(e)) {
        if (e.nodeType !== 1 || seen.has(e)) continue;
        seen.add(e);
        if (canScroll(e)) { const a = e.clientWidth * e.clientHeight; if (a > size) { size = a; best = e; } }
      }
    }
    return best || doc;
  }
  function canScroll(e) {
    return e.scrollHeight > e.clientHeight + 30 && e.clientHeight > 60 && /(auto|scroll|overlay)/.test(getComputedStyle(e).overflowY);
  }

  function snapshot({ max = 8000 } = {}) {
    if (!document.body) return { doc: DOC, text: '', empty: true };
    findBold([...document.querySelectorAll(TICK_SEL)].slice(0, 400));
    const c = collect({ scope: 'screen' });
    const f = fit(c.lines, max);
    const s = scroller();
    const notes = [];
    if (f.left) notes.push(`${f.left} more lines on screen didn't fit here: use find`);
    if (c.behind) notes.push(`${c.behind} controls are covered by something (a dialog or menu), or cut off by a scroll box`);
    const further = [];                      // what the rest of the page is about: its headings
    for (const h of [...document.querySelectorAll('h1,h2,h3,[role=heading]')].slice(0, 400)) {
      const r = h.getBoundingClientRect();
      if (r.top < innerHeight || r.height < 1 || r.width < 1) continue;
      const t = cut(clean(h.innerText), 45);
      if (t && !further.includes(t) && further.push(t) >= 12) break;
    }
    // How many boxes and fields there are in all, when this screen doesn't show them all.
    const shown = c.lines.map((l) => /^(?:\S+ )?\[\d+\] (\S+)/.exec(l.t)).filter(Boolean).map((m) => m[1]);
    const some = (sel, roles) => {
      const n = [...document.querySelectorAll(sel)].filter((e) => roles.has(roleOf(e)) && placed(e)).length;
      return n >= 4 && n > shown.filter((r) => roles.has(r)).length ? n : 0;
    };
    return {
      doc: DOC, text: f.text, notes, above: c.above, below: c.below, further, ticks: some(TICK_SEL, TICKS), fields: some('input:not([type=hidden]),select,textarea', FILLS),
      controls: c.lines.reduce((n, l) => n + (l.parts ? l.parts.filter((p) => p.c).length : l.k === 'ctl' ? 1 : 0), 0),
      words: c.lines.filter((l) => l.k === 'text').reduce((n, l) => n + l.t.length, 0),
      scroll: { top: Math.round(s.scrollTop), view: s.clientHeight, height: s.scrollHeight },
      size: [innerWidth, innerHeight], title: document.title, url: location.href,
    };
  }

  function readPage({ max = 9000, part = 1 } = {}) {
    if (!document.body) return { doc: DOC, text: '', parts: 0 };
    const all = collect({ scope: 'page', controls: false }).lines.map((l) => l.t).join('\n');
    const parts = Math.max(1, Math.ceil(all.length / max));
    const i = Math.min(Math.max(1, part), parts);
    return { doc: DOC, text: all.slice((i - 1) * max, i * max), part: i, parts };
  }

  function find({ text, limit = 14 } = {}) {
    const q = clean(text).toLowerCase();
    if (!q || !document.body) return { doc: DOC, hits: [] };
    const words = q.split(' ').filter((w) => w.length > 1);
    const rank = (t) => { const l = t.toLowerCase(); if (l.includes(q)) return 2; return words.length > 1 && words.every((w) => l.includes(w)) ? 1 : 0; };
    const hits = [];
    const where = (el) => { const r = el.getBoundingClientRect(); return r.bottom <= 0 ? 'above' : r.top >= innerHeight ? 'below' : 'on screen'; };
    const add = (el, line, score) => { if (!hits.some((h) => h.el === el)) hits.push({ el, line, score, where: where(el) }); };
    let n = 0;
    (function walk(node) {
      if (++n > 40000 || hits.length > 200) return;
      if (node.nodeType !== 1 || SKIP.has(node.localName) || node === ui.host) return;
      if (node.checkVisibility && !node.checkVisibility({ visibilityProperty: true })) { if (getComputedStyle(node).display === 'none') return; }
      const role = roleOf(node);
      if (role) {
        const d = describe(node, role), sc = rank(d.replace(/^\[\d+\] \S+/, ''));
        if (sc) { add(node, d, sc); return; }
      } else {
        const own = [...node.childNodes].filter((c) => c.nodeType === 3).map((c) => c.data).join(' ');
        if (clean(own) && rank(clean(own))) {
          const box = node.closest('p,li,td,th,h1,h2,h3,h4,h5,h6,label,dt,dd,figcaption,blockquote') || node;
          add(box, `[${refOf(box)}] text "${cut(textIn(box, 400), 260)}"`, rank(clean(own)));
        }
      }
      const sr = shadowOf(node);
      for (const c of (sr ? sr.children : node.children)) walk(c);
      if (sr) for (const c of node.children) walk(c);
    })(document.body);
    hits.sort((a, b) => b.score - a.score);
    return { doc: DOC, total: hits.length, hits: hits.slice(0, limit).map((h) => ({ line: h.line, where: h.where })) };
  }

  // Ten "Add to cart" buttons: which one is this? The heading (or first words) of the box only it is in.
  function nearOf(el, name) {
    if (!name || !el.parentElement) return '';
    const twins = [...el.getRootNode().querySelectorAll(el.localName)].slice(0, 600).filter((e) => e !== el && clean(e.textContent).length < 200 && nameOf(e, 140) === name);
    if (!twins.length) return '';
    let box = null;
    for (let a = el.parentElement; a && a !== document.body && !twins.some((t) => a.contains(t)); a = a.parentElement) box = a;
    if (!box) return '';
    const head = box.querySelector('h1,h2,h3,h4,h5,h6,[role=heading]');
    if (head && clean(head.innerText)) return clean(head.innerText) === name ? '' : cut(clean(head.innerText), 50);
    const t = clean(textIn(box, 300).replace(name, ' '));       // no heading: a short row's own words, not a whole menu
    return t.length <= 60 ? t : '';
  }

  // ---------------------------------------------------------------- facts for the approval step
  function facts(el) {
    const role = roleOf(el) || 'clickable';
    const form = el.form || el.closest('form');
    const f = { role, name: nameOf(el, 140), tag: el.localName, type: (el.type || '').toLowerCase(), secret: secretOf(el),
      near: nearOf(el, nameOf(el, 140)), disabled: isDisabled(el), editable: role === 'textbox' || role === 'combobox' || role === 'spinbutton', multiline: el.localName === 'textarea' || el.isContentEditable };
    if (el.localName === 'a') { f.href = el.href; f.download = el.hasAttribute('download'); f.newTab = el.target === '_blank'; }
    f.submits = !!form && ((el.localName === 'button' && el.type === 'submit') || (el.localName === 'input' && ['submit', 'image'].includes(f.type)));
    if (form) {
      const fields = [...form.elements].filter((e) => roleOf(e) === 'textbox');
      f.form = {
        method: (form.getAttribute('method') || 'get').toLowerCase(),
        search: form.getAttribute('role') === 'search' || !!form.closest('[role=search]') || (fields.length === 1 && (fields[0].type === 'search' || /^(q|query|search|s|keyword|keywords|k|search_query|field-keywords)$/i.test(fields[0].name || '')
          || /search/i.test(`${fields[0].placeholder || ''} ${labelText(fields[0])}`))),
        fields: fields.length, secret: fields.some((e) => secretOf(e)),
        personal: fields.some((e) => e.localName === 'textarea' || ['email', 'tel'].includes(e.type) || /name|email|phone|address|message|comment/i.test(e.name || e.id || '')),
      };
    }
    const wrap = el.closest('[role=dialog],[role=alertdialog],dialog');
    if (wrap) f.dialog = cut(clean(labelText(wrap) || textIn(wrap, 160)), 160);
    return f;
  }

  // ---------------------------------------------------------------- finding it again, and where to click
  function toTop(x, y) {
    // Frames of the same site can say where they sit; a frame from another site can't (null).
    let w = window;
    while (w !== w.top) {
      let fe = null;
      try { fe = w.frameElement; } catch { return null; }
      if (!fe) return null;
      const r = fe.getBoundingClientRect(), cs = getComputedStyle(fe);
      x += r.left + fe.clientLeft + parseFloat(cs.paddingLeft || 0);
      y += r.top + fe.clientTop + parseFloat(cs.paddingTop || 0);
      w = w.parent;
    }
    return { x, y };
  }

  function check(ref, doc) {
    if (doc && doc !== DOC) return { error: 'moved' };
    const el = elOf(ref);
    return el ? { el } : { error: 'gone' };
  }

  async function locate({ ref, doc, scroll = true }) {
    const c = check(ref, doc);
    if (c.error) return c;
    const el = c.el, box = boxOf(el);
    let p = hitPoint(el);
    const r0 = box.getBoundingClientRect();
    const edge = r0.top < 8 || r0.bottom > innerHeight - 8;
    if (scroll && (!p || (edge && r0.height < innerHeight * 0.8))) {
      box.scrollIntoView({ block: 'center', inline: 'nearest', behavior: 'instant' });
      await sleep(90);
      p = hitPoint(el);
      if (!p) { await sleep(350); p = hitPoint(el); }
    }
    const out = { facts: facts(el), doc: DOC, ref: refOf(el) };
    if (TICKS.has(out.facts.role)) { out.on = stateOf(el); out.row = rowWords(el, rowBox(el, TICK_SEL), out.facts.name); }
    const r = box.getBoundingClientRect();
    const tl = toTop(r.left, r.top);
    out.rect = tl ? { x: tl.x, y: tl.y, w: r.width, h: r.height } : null;
    if (p) out.point = toTop(p.x, p.y);
    else {
      const mid = deepFrom(Math.min(Math.max(r.left + r.width / 2, 0), innerWidth - 1), Math.min(Math.max(r.top + r.height / 2, 0), innerHeight - 1));
      const cover = mid && mid.closest('[role=dialog],dialog,[aria-modal=true],header,nav') || mid;
      out.covered = cover ? cut(nameOf(cover, 80) || textIn(cover, 80) || cover.localName, 80) : 'nothing (it has no size on screen)';
    }
    return out;
  }

  // Without real input (another program holds the browser's debugger, or a frame from another site).
  async function clickHere({ ref, doc, twice }) {
    const c = check(ref, doc);
    if (c.error) return c;
    const el = c.el, r = el.getBoundingClientRect();
    const p = hitPoint(el) || { x: r.left + r.width / 2, y: r.top + r.height / 2 };
    const target = belongs(el, deepFrom(p.x, p.y)) ? deepFrom(p.x, p.y) : el;
    const o = { bubbles: true, cancelable: true, composed: true, clientX: p.x, clientY: p.y, button: 0, view: window };
    const press = (n) => {
      target.dispatchEvent(new PointerEvent('pointerdown', { ...o, buttons: 1, pointerId: 1, isPrimary: true, pointerType: 'mouse' }));
      target.dispatchEvent(new MouseEvent('mousedown', { ...o, buttons: 1, detail: n }));
      if (el.focus) el.focus({ preventScroll: true });
      target.dispatchEvent(new PointerEvent('pointerup', { ...o, pointerId: 1, isPrimary: true, pointerType: 'mouse' }));
      target.dispatchEvent(new MouseEvent('mouseup', { ...o, detail: n }));
      if (typeof target.click === 'function') target.click(); else target.dispatchEvent(new MouseEvent('click', { ...o, detail: n }));
    };
    target.dispatchEvent(new PointerEvent('pointerover', { ...o, pointerType: 'mouse' }));
    target.dispatchEvent(new MouseEvent('mouseover', o));
    press(1);
    if (twice) { press(2); target.dispatchEvent(new MouseEvent('dblclick', { ...o, detail: 2 })); }
    return { ok: true };
  }

  // ---------------------------------------------------------------- typing and choosing
  const PICKER_TYPES = new Set(['date', 'time', 'datetime-local', 'month', 'week', 'color', 'range']);
  function editableOf(el) {
    if (['input', 'textarea'].includes(el.localName) || el.isContentEditable) return el;
    return el.querySelector('input:not([type=hidden]),textarea,[contenteditable=""],[contenteditable=true]') || el;
  }
  const valueOf = (el) => (el.value !== undefined && el.localName !== 'button' ? el.value : (el.isContentEditable ? el.innerText : ''));
  function setNative(el, v) {
    const proto = el.localName === 'textarea' ? HTMLTextAreaElement.prototype : HTMLInputElement.prototype;
    Object.getOwnPropertyDescriptor(proto, 'value').set.call(el, v);
    el.dispatchEvent(new InputEvent('input', { bubbles: true, composed: true, inputType: 'insertText', data: v }));
    el.dispatchEvent(new Event('change', { bubbles: true }));
  }
  function focusField({ ref, doc, add }) {
    const c = check(ref, doc);
    if (c.error) return c;
    const el = editableOf(c.el);
    if (secretOf(el)) return { error: 'secret', what: secretOf(el) };
    if (el.readOnly || isDisabled(el)) return { error: 'readonly' };
    if (el.getRootNode().activeElement !== el) el.focus({ preventScroll: true });
    if (el.localName === 'input' && PICKER_TYPES.has(el.type)) return { ok: true, picker: el.type };
    if (el.isContentEditable) {
      const s = getSelection(), rg = document.createRange();
      rg.selectNodeContents(el);
      if (add) rg.collapse(false);
      s.removeAllRanges(); s.addRange(rg);
    } else {
      try { if (add) el.setSelectionRange(el.value.length, el.value.length); else el.select(); } catch { /* number fields */ if (!add) el.select && el.select(); }
    }
    return { ok: true, had: clean(valueOf(el)).length > 0 };
  }
  function typeHere({ ref, doc, text, add, force }) {
    const c = check(ref, doc);
    if (c.error) return c;
    const el = editableOf(c.el);
    if (secretOf(el)) return { error: 'secret', what: secretOf(el) };
    if (el.localName === 'input' && el.type === 'date' && /\p{L}{3}/u.test(text) && /\d{4}/.test(text)) {      // "25 March 2027": only with the month in words, 3/4 could be either
      const d = new Date(text);
      if (!Number.isNaN(d.getTime())) text = `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, '0')}-${String(d.getDate()).padStart(2, '0')}`;
    }
    if (el.localName === 'input' && PICKER_TYPES.has(el.type)) { setNative(el, text); return { ok: true, value: el.value, refused: el.value === '' && text !== '' }; }
    if (!force) {
      let done = false;
      try { done = document.execCommand('insertText', false, text); } catch { /* fall through */ }
      if (done && clean(valueOf(el)).includes(clean(text).slice(0, 40))) return { ok: true, value: valueOf(el) };
    }
    if (el.isContentEditable) { el.textContent = (add ? el.textContent : '') + text; el.dispatchEvent(new InputEvent('input', { bubbles: true, composed: true, inputType: 'insertText', data: text })); } else setNative(el, (add ? el.value : '') + text);
    return { ok: true, value: valueOf(el) };
  }
  function readField({ ref, doc }) {
    const c = check(ref, doc);
    if (c.error) return c;
    const el = editableOf(c.el);
    return secretOf(el) ? { value: '' } : { value: cut(String(valueOf(el)), 400) };
  }
  function optionOf(el, option) {
    const want = clean(option).toLowerCase(), opts = [...el.options];
    return opts.find((o) => clean(o.text).toLowerCase() === want) || opts.find((o) => o.value.toLowerCase() === want)
      || opts.find((o) => clean(o.text).toLowerCase().startsWith(want)) || opts.find((o) => want && clean(o.text).toLowerCase().includes(want));
  }
  const optionsOf = (el) => [...el.options].map((o) => clean(o.text)).filter(Boolean).slice(0, 40);
  function choose({ ref, doc, option }) {
    const c = check(ref, doc);
    if (c.error) return c;
    const el = c.el;
    if (el.localName !== 'select') return { error: 'notlist' };
    const hit = optionOf(el, option);
    if (!hit) return { error: 'nooption', options: optionsOf(el) };
    el.focus({ preventScroll: true });
    if (el.multiple) hit.selected = true; else el.value = hit.value;
    if (!hit.selected) hit.selected = true;
    el.dispatchEvent(new Event('input', { bubbles: true, composed: true }));
    el.dispatchEvent(new Event('change', { bubbles: true }));
    return { ok: true, chosen: clean(hit.text) };
  }
  function keyHere({ key, code, ctrl, shift, alt, meta }) {
    let el = document.activeElement || document.body;
    for (let sr = shadowOf(el); sr && sr.activeElement; sr = shadowOf(el)) el = sr.activeElement;
    const o = { key, code, bubbles: true, cancelable: true, composed: true, ctrlKey: !!ctrl, shiftKey: !!shift, altKey: !!alt, metaKey: !!meta };
    const go = el.dispatchEvent(new KeyboardEvent('keydown', o));
    if (go && key === 'Enter') {
      if (el.form && el.localName === 'input') el.form.requestSubmit(); else if (['a', 'button'].includes(el.localName)) el.click();
    }
    el.dispatchEvent(new KeyboardEvent('keyup', o));
    return { ok: true };
  }
  function focused() {
    let el = document.activeElement;
    for (let sr = el && shadowOf(el); sr && sr.activeElement; sr = shadowOf(el)) el = sr.activeElement;
    if (!el || el === document.body || el.localName === 'iframe') return { facts: null };
    return { facts: facts(el), doc: DOC };
  }

  // ---------------------------------------------------------------- many at once
  const TICK_SEL = 'input[type=checkbox],input[type=radio],' + [...TICKS].map((r) => `[role=${r}]`).join(',');

  // The box a number means: itself, or the only one in it, or the only one in its row (a row's words are
  // what find gives a number to).
  function tickOf(el) {
    if (TICKS.has(roleOf(el))) return el;
    if (el.localName === 'label' && el.control && TICKS.has(roleOf(el.control))) return el.control;
    for (const box of [el, el.closest('label,tr,[role=row],li,[role=listitem],[role=option]')]) {
      const all = box ? box.querySelectorAll(TICK_SEL) : [];
      if (all.length === 1) return all[0];
      if (all.length) return null;
    }
    return null;
  }
  // What a control belongs to: the biggest box around it that holds no other of its kind, as long as that is short.
  function rowBox(el, sel) {
    let box = null;
    for (let a = el.parentElement; a && a !== document.body && a.querySelectorAll(sel).length === 1; a = a.parentElement) {
      const row = a.matches('tr,[role=row],li,[role=listitem]');
      if (clean(a.textContent).length > 600 || (!row && a.querySelectorAll('input:not([type=hidden]),select,textarea').length > 1)) break;
      box = a;
      if (row) break;
    }
    return box;
  }
  function rowWords(el, box, name) {
    if (!box) return '';
    const t = clean((box.getAttribute('role') === 'row' && labelText(box)) || box.innerText);
    const rest = clean(t.replace(name, ' '));
    return /[\p{L}\p{N}]/u.test(rest) ? cut(rest, 110) : '';
  }
  const heavy = (box) => [...box.querySelectorAll('*')].slice(0, 60).some((e) => [...e.childNodes].some((c) => c.nodeType === 3 && c.data.trim().length > 1) && Number(getComputedStyle(e).fontWeight) >= 600);
  function findBold(boxes) {
    const rows = boxes.map((e) => ({ e, box: rowBox(e, TICK_SEL) })).filter((r) => r.box && rowWords(r.e, r.box, nameOf(r.e, 140)));
    const bold = rows.filter((r) => heavy(r.box));
    inBold = new Set(bold.length < rows.length ? bold.map((r) => r.e) : []);
  }
  // Somewhere a person could see it. Fields parked off the page are traps for robots.
  const placed = (el) => [el, ...(el.labels || [])].some((e) => { const r = e.getBoundingClientRect(); return r.width > 1 && r.height > 1 && r.right + scrollX > 0 && r.bottom + scrollY > 0; });

  /* Every checkbox (or field) of the page, on the screen or not, one per line with what it belongs to.
   * words: only those that have all of these in their name, row or heading. */
  function listControls({ kind = 'checkboxes', max = 9000, part = 1, words = '' } = {}) {
    if (!document.body) return { doc: DOC, text: '', total: 0, on: 0, part: 1, parts: 0 };
    const ticks = kind !== 'fields', want = ticks ? TICKS : FILLS, found = [];
    let n = 0, head = '';
    const ofForm = (e) => !!e.form && [...e.form.elements].some((x) => FILLS.has(roleOf(x)));      // a form's own boxes are filled in with it
    (function walk(node) {
      if (++n > 40000 || node.nodeType !== 1 || SKIP.has(node.localName) || node === ui.host) return;
      const cs = getComputedStyle(node), role = roleOf(node), box1 = TICKS.has(role), mine = want.has(role) || (!ticks && box1 && ofForm(node));
      if (cs.display === 'none' && !(mine && box1 && boxOf(node) !== node && getComputedStyle(boxOf(node)).visibility === 'visible')) return;
      if (Number(cs.opacity) < 0.05 && !(mine && box1)) return;
      if (/^(h[1-6]|legend)$/.test(node.localName) || node.getAttribute('role') === 'heading') head = cut(clean(node.innerText), 70) || head;
      if (mine) {
        if ((cs.visibility === 'visible' || cs.display === 'none') && placed(node)) {
          const name = nameOf(node, 140), box = ticks ? rowBox(node, TICK_SEL) : null;
          found.push({ el: node, role, head, box, name, row: ticks ? rowWords(node, box, name) : nearOf(node, name) });
        }
        return;
      }
      const sr = shadowOf(node);
      if (sr) for (const c of sr.children) walk(c);
      for (const c of node.children) walk(c);
    })(document.body);
    if (ticks) findBold(found.map((r) => r.el));
    const q = clean(words).toLowerCase().split(' ').filter(Boolean);
    const rows = found.filter((r) => { const t = `${r.name} ${r.row} ${r.head}`.toLowerCase(); return q.every((w) => t.includes(w)); });
    const parts = [''];
    rows.forEach((r, i) => {
      const line = `${r.head && r.head !== rows[i - 1]?.head ? `# ${r.head}\n` : ''}${describe(r.el, r.role)}${r.row ? ` at: ${r.row}` : ''}\n`;
      if (parts[parts.length - 1].length + line.length > max && parts[parts.length - 1]) parts.push('');
      parts[parts.length - 1] += line;
    });
    const at = Math.min(Math.max(1, part), parts.length);
    return { doc: DOC, text: parts[at - 1].trim(), total: rows.length, all: found.length, refs: rows.map((r) => refOf(r.el)), bold: ticks ? rows.filter((r) => inBold.has(r.el)).map((r) => refOf(r.el)) : [], on: ticks ? rows.filter((r) => stateOf(r.el) === 'on').length : 0, part: at, parts: parts.length };
  }

  // What a list of numbers stands for, before anything is touched. items: [{ref, text?}]
  function plan({ doc, items, ticks }) {
    if (doc && doc !== DOC) return { error: 'moved' };
    return { doc: DOC, items: items.map(({ ref, text }) => {
      const given = elOf(ref);
      if (!given) return { error: 'gone' };
      let e = given;
      if (ticks) e = tickOf(given); else if (!FILLS.has(roleOf(given)) && !TICKS.has(roleOf(given))) {
        const inside = [...given.querySelectorAll('input:not([type=hidden]),textarea,select')].filter((x) => FILLS.has(roleOf(x)));
        e = inside.length === 1 ? inside[0] : null;
      }
      if (!e) return { error: 'kind', facts: facts(given) };
      const f = facts(e), out = { ref: refOf(e), facts: f };
      if (TICKS.has(f.role)) { out.on = stateOf(e); out.row = rowWords(e, rowBox(e, TICK_SEL), f.name); out.bold = inBold.has(e); } else if (!f.secret) out.value = f.role === 'dropdown' ? clean(e.selectedOptions[0]?.text) : cut(String(valueOf(editableOf(e))), 400);
      if (f.role === 'dropdown' && text !== undefined) { const o = optionOf(e, text); if (o) out.option = clean(o.text); else { out.error = 'nooption'; out.options = optionsOf(e); } }
      if (editableOf(e).readOnly) out.readonly = true;
      if (TICKS.has(f.role) && !out.error && told.has(e) && told.get(e) !== boxWords(e)) out.error = 'changed';
      return out;
    }), bold: inBold.size };
  }
  // A page that draws its list anew after every tick: the same box again, if exactly one fits.
  function refind({ doc, was }) {
    if (doc && doc !== DOC) return { error: 'moved' };
    const fits = [];
    (function walk(node) {
      if (node.nodeType !== 1 || SKIP.has(node.localName) || node === ui.host) return;
      if (roleOf(node) === was.role && nameOf(node, 140) === was.name && (!TICKS.has(was.role) || rowWords(node, rowBox(node, TICK_SEL), was.name) === was.row) && nearOf(node, was.name) === was.near) fits.push(node);
      const sr = shadowOf(node);
      if (sr) for (const c of sr.children) walk(c);
      for (const c of node.children) walk(c);
    })(document.body);
    return fits.length === 1 ? { ref: refOf(fits[0]) } : { error: 'gone' };
  }
  // What is still empty in the form one of these is in: a small model says "filled in" with the name left out.
  function blanks({ ref, doc }) {
    const c = check(ref, doc), form = c.el && c.el.form;
    if (!form) return { left: [] };
    const empty = (e) => (e.localName === 'select' ? !e.value || (e.selectedIndex === 0 && /^\W*(choose|select|pick|please)\b/i.test(clean(e.options[0]?.text))) : !clean(valueOf(e)));
    const left = [...form.elements].filter((e) => FILLS.has(roleOf(e)) && !isDisabled(e) && !e.readOnly && placed(e) && empty(e));
    return { left: left.slice(0, 15).map((e) => `[${refOf(e)}] ${cut(nameOf(e), 50)}${secretOf(e) ? ' (only the user fills this in)' : ''}`) };
  }
  function stateNow({ ref, doc }) {
    const c = check(ref, doc);
    return c.error ? c : { on: stateOf(c.el) };
  }

  async function scroll({ direction = 'down', ref, doc }) {
    let box = null;
    if (ref) {
      const c = check(ref, doc);
      if (c.error) return c;
      for (let e = c.el; e; e = up(e)) if (e.nodeType === 1 && canScroll(e)) { box = e; break; }
    }
    box = box || scroller();
    const was = box.scrollTop, step = Math.max(120, (box.clientHeight || innerHeight) * 0.82);
    const to = { down: was + step, up: was - step, top: 0, bottom: box.scrollHeight }[direction];
    if (to === undefined) return { error: 'direction' };
    box.scrollTo({ top: to, behavior: 'instant' });
    await sleep(260);
    return { ok: true, moved: Math.abs(box.scrollTop - was) > 3, atEnd: box.scrollTop + box.clientHeight >= box.scrollHeight - 4, atTop: box.scrollTop < 4 };
  }

  function quiet({ calm = 320, max = 2500 } = {}) {
    // Resolves once the page has stopped changing for a moment.
    return new Promise((done) => {
      let t = 0;
      const end = () => { mo.disconnect(); clearTimeout(t); clearTimeout(lim); done({ ok: true, ready: document.readyState }); };
      const mo = new MutationObserver((ms) => {
        if (ms.every((m) => m.target === ui.host)) return;
        clearTimeout(t); t = setTimeout(end, calm);
      });
      mo.observe(document.documentElement, { childList: true, subtree: true, characterData: true });
      t = setTimeout(end, calm);
      const lim = setTimeout(end, max);
    });
  }

  // Just arrived, and next to nothing here or a "loading" sign showing? Results often come a moment later.
  async function fill({ max = 2200 } = {}) {
    const t0 = Date.now();
    const busy = () => [...document.querySelectorAll('[aria-busy=true],[role=progressbar]')].some((e) => { const r = e.getBoundingClientRect(); return r.width > 0 && r.height > 0 && r.top < innerHeight && r.bottom > 0; });
    while (Date.now() - t0 < max) {
      const c = document.body ? collect({ scope: 'screen' }).lines : [];
      if (!busy() && (c.filter((l) => l.k === 'ctl').length >= 3 || c.some((l) => l.parts?.length > 5) || c.reduce((n, l) => n + l.t.length, 0) > 500)) break;
      await sleep(250);
    }
    return Date.now() - t0 > 200 ? quiet({ calm: 200, max: 800 }) : { ok: true };
  }

  // ---------------------------------------------------------------- what the person sees
  const CSS = `
    :host{all:initial}
    *{box-sizing:border-box}
    .layer{position:fixed;inset:0;pointer-events:none;font:500 12px/1.35 system-ui,"Segoe UI",sans-serif;color:var(--ink)}
    .frame{position:fixed;inset:0;border:2px solid var(--accent);opacity:0;transition:opacity .25s;box-shadow:inset 0 0 26px color-mix(in srgb,var(--accent) 42%,transparent)}
    .on .frame{opacity:.95}
    .ptr{position:fixed;left:0;top:0;width:24px;height:24px;opacity:0;transition:transform .28s cubic-bezier(.3,.7,.2,1),opacity .2s;filter:drop-shadow(0 1px 2px rgba(0,0,0,.45))}
    .ptr.show{opacity:1}
    .ptr i{position:absolute;left:-9px;top:-9px;width:22px;height:22px;border-radius:50%;border:2px solid var(--accent);opacity:0}
    .ptr.press i{animation:press .42s ease-out}
    @keyframes press{from{opacity:.95;transform:scale(.3)}to{opacity:0;transform:scale(1.7)}}
    .box{position:fixed;border:2px solid var(--accent);border-radius:5px;background:color-mix(in srgb,var(--accent) 13%,transparent)}
    .box.soft{border-style:dashed;background:none}
    .num{position:absolute;left:-2px;top:-2px;transform:translate(-40%,-50%);min-width:19px;height:19px;padding:0 5px;border-radius:10px;
      background:var(--accent);color:var(--accent-ink);font:700 11px/19px system-ui,"Segoe UI",sans-serif;text-align:center}
    .tip{position:fixed;max-width:min(420px,80vw);padding:5px 9px;border-radius:7px;background:var(--panel);color:var(--ink);
      border:1px solid var(--line);box-shadow:0 4px 14px rgba(0,0,0,.28);white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
    .tip b{font-weight:650}.tip span{color:var(--muted)}
    .help{position:fixed;left:50%;top:14px;transform:translateX(-50%);padding:8px 14px;border-radius:9px;background:var(--panel);
      color:var(--ink);border:1px solid var(--line);box-shadow:0 6px 22px rgba(0,0,0,.3);white-space:nowrap}
    .help kbd{font:600 11px system-ui,"Segoe UI",sans-serif;border:1px solid var(--line);border-bottom-width:2px;border-radius:4px;padding:0 5px;margin:0 1px}
    .catch{position:fixed;inset:0;pointer-events:auto;cursor:crosshair;background:transparent}
    iframe{position:fixed;border:0;border-radius:12px;pointer-events:auto;color-scheme:normal;background:transparent;width:340px;height:150px;
      box-shadow:0 10px 34px rgba(0,0,0,.32)}
    .mark{position:fixed;padding:0 4px;border-radius:4px;background:#ffe14a;color:#141414;font:700 11px/15px system-ui,"Segoe UI",sans-serif;box-shadow:0 0 0 1px #141414}
    @media (prefers-reduced-motion:reduce){.ptr,.frame{transition:none}.ptr.press i{animation:none}}
  `;
  const ui = { host: null, root: null, layer: null };
  const el = (cls, tag = 'div') => { const e = document.createElement(tag); if (cls) e.className = cls; return e; };

  function openUi() {
    if (ui.host && ui.host.isConnected) return ui;
    const host = document.createElement('div');
    host.setAttribute('popover', 'manual');
    const st = host.style;
    for (const [k, v] of Object.entries({ all: 'initial', position: 'fixed', inset: '0', width: '100vw', height: '100vh', margin: '0', padding: '0', border: '0',
      background: 'none', 'pointer-events': 'none', overflow: 'visible', 'z-index': '2147483647', 'max-width': 'none', 'max-height': 'none' })) st.setProperty(k, v, 'important');
    const root = host.attachShadow({ mode: 'closed' });
    const sheet = new CSSStyleSheet();
    sheet.replaceSync(CSS);
    root.adoptedStyleSheets = [sheet];
    const layer = el('layer');
    root.append(layer);
    const frame = el('frame');
    const ptr = el('ptr');
    const NS = 'http://www.w3.org/2000/svg', svg = document.createElementNS(NS, 'svg'), path = document.createElementNS(NS, 'path');
    svg.setAttribute('width', '24'); svg.setAttribute('height', '24'); svg.setAttribute('viewBox', '0 0 24 24');
    path.setAttribute('d', 'M4 2.6 19.6 11.4 12.4 13.2 9 20z');
    path.style.fill = 'var(--accent)'; path.style.stroke = '#fff'; path.style.strokeWidth = '1.6'; path.style.strokeLinejoin = 'round';
    svg.append(path);
    ptr.append(el('', 'i'), svg);
    layer.append(frame, ptr);
    document.documentElement.append(host);
    Object.assign(ui, { host, root, layer, frame, ptr });
    paint(ui.theme);
    front();
    return ui;
  }
  function front() { try { ui.host.hidePopover(); } catch { /* wasn't shown */ } try { ui.host.showPopover(); } catch { /* no popover: z-index does it */ } }
  function paint(theme) {
    ui.theme = Object.assign({ accent: '#c25b3a', 'accent-ink': '#ffffff', panel: '#ffffff', ink: '#2b2926', muted: '#6b6660', line: '#dcd8cf' }, theme || ui.theme || {});
    if (ui.layer) for (const [k, v] of Object.entries(ui.theme)) ui.layer.style.setProperty('--' + k, v);
  }

  const place = (box, r) => { box.style.left = r.x + 'px'; box.style.top = r.y + 'px'; box.style.width = r.w + 'px'; box.style.height = r.h + 'px'; };
  const rectOf = (e) => { const r = e.getBoundingClientRect(); return { x: r.left, y: r.top, w: r.width, h: r.height }; };

  let ring = null, bubble = null, bubbleAt = null, picks = [], timer = 0;

  // Outlines stay on their elements: moved when something scrolls or resizes, and looked at now and
  // then for layout changes. Nothing runs once nothing is drawn.
  function redraw() {
    if (!ring && !picks.length && !bubble) { follow(false); return; }
    if (ring && ring.el && ring.el.isConnected) place(ring.box, rectOf(ring.el));
    for (const p of picks) {
      const r = p.el ? (p.el.isConnected ? rectOf(p.el) : null) : { x: p.area.x - scrollX, y: p.area.y - scrollY, w: p.area.w, h: p.area.h };
      p.box.style.display = r ? '' : 'none';
      if (r) place(p.box, r);
    }
    if (bubble && bubbleAt) setBubble();
  }
  function follow(on = true) {
    if (on && !timer) {
      timer = setInterval(redraw, 400);
      window.addEventListener('scroll', redraw, { capture: true, passive: true });
      window.addEventListener('resize', redraw, { passive: true });
    } else if (!on && timer) {
      clearInterval(timer); timer = 0;
      window.removeEventListener('scroll', redraw, { capture: true });
      window.removeEventListener('resize', redraw);
    }
    if (on) redraw();
  }

  function show({ working, theme } = {}) {
    if (!TOP) return { ok: true };
    openUi();
    if (theme) paint(theme);
    ui.layer.classList.toggle('on', !!working);
    if (working) front();
    if (!working) { ui.ptr.classList.remove('show'); unring(); }
    return { ok: true };
  }
  async function pointAt({ x, y, press }) {
    openUi();
    const p = ui.ptr;
    if (!p.classList.contains('show')) { p.style.transition = 'none'; p.style.transform = `translate(${innerWidth / 2}px,${innerHeight / 2}px)`; void p.offsetWidth; p.style.transition = ''; }
    p.classList.add('show');
    p.style.transform = `translate(${x - 4}px,${y - 3}px)`;
    await sleep(300);
    if (press) { p.classList.remove('press'); void p.offsetWidth; p.classList.add('press'); }
    return { ok: true };
  }
  function unring() { if (ring) { ring.box.remove(); ring = null; } return { ok: true }; }
  function outline({ ref, doc, rect }) {
    openUi();
    unring();
    const e = ref ? check(ref, doc).el : null;
    if (!e && !rect) return { ok: false };
    const box = el('box');
    ui.layer.append(box);
    ring = { el: e || null, box };
    if (!e) place(box, rect);
    front();
    follow();
    return { ok: true };
  }

  // The small window next to an element: the extension's own page in a frame, so the site can neither
  // read what is typed there nor press its buttons.
  function openBubble({ src, rect, ref, doc, height = 150 }) {
    openUi();
    closeBubble();
    const f = document.createElement('iframe');
    f.src = src;
    f.style.height = height + 'px';
    f.setAttribute('allowtransparency', 'true');
    ui.layer.append(f);
    bubble = f;
    bubbleAt = { el: ref ? check(ref, doc).el || null : null, rect };
    setBubble();
    front();
    follow();
    return { ok: true };
  }
  function setBubble() {
    const r = bubbleAt.el && bubbleAt.el.isConnected ? rectOf(bubbleAt.el) : bubbleAt.rect;
    const w = Math.min(340, innerWidth - 16), h = bubble.offsetHeight || 150;
    let x = Math.min(Math.max(8, r.x), innerWidth - w - 8);
    let y = r.y + r.h + 10;
    if (y + h > innerHeight - 8) y = r.y - h - 10;
    if (y < 8) { y = Math.min(Math.max(8, r.y + 10), innerHeight - h - 8); x = Math.min(r.x + r.w + 10, innerWidth - w - 8); }
    bubble.style.width = w + 'px'; bubble.style.left = x + 'px'; bubble.style.top = y + 'px';
  }
  function sizeBubble({ height }) { if (bubble) { bubble.style.height = Math.min(Math.max(48, height), innerHeight - 16) + 'px'; setBubble(); } return { ok: true }; }
  function closeBubble() { if (bubble) { bubble.remove(); bubble = null; bubbleAt = null; } return { ok: true }; }

  // ---------------------------------------------------------------- pointing at things
  let picker = null;

  const GROUP = { textbox: 'field', combobox: 'field', spinbutton: 'field', dropdown: 'field', link: 'link', button: 'button', checkbox: 'button', radio: 'button', switch: 'button', tab: 'button', menuitem: 'button', option: 'button' };
  function kindOf(e) {
    const role = roleOf(e);
    if (role) return GROUP[role] || 'button';
    const tag = e.localName;
    if (tag === 'img' || tag === 'picture' || tag === 'svg' || tag === 'canvas' || tag === 'video') return 'picture';
    if (tag === 'form') return 'form';
    if (tag === 'table' || tag === 'tbody' || tag === 'tr' || tag === 'td' || tag === 'th' || e.closest('table')) return 'table';
    if (tag === 'ul' || tag === 'ol') return 'list';
    if ([...e.querySelectorAll('input:not([type=hidden]),textarea,select')].length >= 2) return 'form';
    return 'text';
  }
  const KIND_WORD = { field: 'field', link: 'link', button: 'button', picture: 'picture', form: 'form', table: 'table', list: 'list', text: 'text', area: 'area' };

  function pickInfo(e) {
    const kind = kindOf(e), role = roleOf(e);
    const target = kind === 'table' && !['table'].includes(e.localName) ? (e.closest('table') || e) : e;
    const label = nameOf(target, 80) || KIND_WORD[kind];
    const inside = kind === 'form' || kind === 'text' || kind === 'list' || kind === 'table' ? collect({ scope: 'page', root: target }).lines.map((l) => l.t).join('\n') : '';
    return {
      doc: DOC, ref: refOf(target), kind, word: KIND_WORD[kind], label: cut(label, 80),
      line: role ? describe(target, role) + (nearOf(target, nameOf(target, 140)) ? ` (the one at "${nearOf(target, nameOf(target, 140))}")` : '') : `[${refOf(target)}] ${KIND_WORD[kind]}`,
      text: cut(inside || (role ? '' : textIn(target, 1500)), 4000),
      rect: rectOf(target), src: target.localName === 'img' ? target.currentSrc || target.src : '',
    };
  }

  function startPicker({ theme, count = 0 } = {}) {
    stopPicker();
    openUi();
    if (theme) paint(theme);
    closeBubble();
    front();
    const pad = el('catch'), hover = el('box'), tip = el('tip'), help = el('help');
    hover.style.display = tip.style.display = 'none';
    const kbd = (t) => { const k = el('', 'kbd'); k.textContent = t; return k; };
    help.append('Click something, or drag a box. ', kbd('↑'), ' wider  ', kbd('Shift'), ' pick several  ', kbd('Esc'), ' stop');
    ui.layer.append(hover, tip, help, pad);
    let cur = null, chain = [], from = null, area = null, mouse = { x: 0, y: 0 };

    const under = (x, y) => {
      pad.style.pointerEvents = 'none';
      if (bubble) bubble.style.pointerEvents = 'none';
      let e = deepFrom(x, y);
      pad.style.pointerEvents = '';
      if (bubble) bubble.style.pointerEvents = '';
      if (!e || e === document.documentElement) return null;
      for (let n = e, i = 0; n && i < 6; n = up(n), i++) {      // the button, not the icon in it
        if (n.nodeType === 1 && (roleOf(n) || n.hasAttribute('onclick'))) { const r = n.getBoundingClientRect(); if (r.width * r.height < innerWidth * innerHeight * 0.5) return n; }
      }
      if (e.namespaceURI === 'http://www.w3.org/2000/svg') e = e.closest('svg') || e;
      return e;
    };
    const paintHover = () => {
      if (!cur) { hover.style.display = tip.style.display = 'none'; return; }
      hover.style.display = tip.style.display = '';
      place(hover, rectOf(cur));
      const kind = kindOf(cur);
      tip.replaceChildren();
      const b = el('', 'b'), s = el('', 'span');
      b.textContent = KIND_WORD[kind]; s.textContent = ' ' + cut(nameOf(cur, 70), 70);
      tip.append(b, s);
      const r = cur.getBoundingClientRect(), t = tip.getBoundingClientRect();
      tip.style.left = Math.min(Math.max(6, r.left), innerWidth - t.width - 6) + 'px';
      tip.style.top = (r.top > 40 ? Math.max(6, r.top - t.height - 6) : Math.min(r.bottom + 6, innerHeight - t.height - 6)) + 'px';
    };
    const move = (e) => {
      mouse = { x: e.clientX, y: e.clientY };
      if (from && (area || Math.hypot(e.clientX - from.x, e.clientY - from.y) > 9)) {
        if (!area) { area = el('box'); area.classList.add('soft'); ui.layer.append(area); hover.style.display = tip.style.display = 'none'; }
        place(area, { x: Math.min(from.x, e.clientX), y: Math.min(from.y, e.clientY), w: Math.abs(e.clientX - from.x), h: Math.abs(e.clientY - from.y) });
        return;
      }
      cur = under(e.clientX, e.clientY); chain = [];
      paintHover();
    };
    const send = (pick, more) => {
      try { chrome.runtime.sendMessage({ to: 'panel', kind: 'picked', pick, more }).catch(() => {}); } catch { /* the extension was reloaded */ }
    };
    const down = (e) => { if (e.button !== 0) return; e.preventDefault(); e.stopPropagation(); from = { x: e.clientX, y: e.clientY }; pad.setPointerCapture(e.pointerId); };
    const upp = (e) => {
      if (!from) return;
      e.preventDefault(); e.stopPropagation();
      const more = e.shiftKey;
      if (area) {
        const r = area.getBoundingClientRect();
        area.remove(); area = null; from = null;
        if (r.width < 8 || r.height < 8) return;
        const c = collect({ scope: 'screen', area: { left: r.left, top: r.top, right: r.right, bottom: r.bottom } });
        send({ doc: DOC, ref: 0, kind: 'area', word: 'area', label: cut(clean(c.lines.map((l) => l.t.replace(/\[\d+\] /g, '')).join(' ')) || 'part of the page', 60), line: 'an area of the screen',
          text: fit(c.lines, 4000).text, rect: { x: r.left, y: r.top, w: r.width, h: r.height }, area: { x: r.left + scrollX, y: r.top + scrollY, w: r.width, h: r.height } }, more);
      } else {
        from = null;
        const t = cur || under(e.clientX, e.clientY);
        if (!t) return;
        send(pickInfo(t), more);
      }
      if (!more) stopPicker();
    };
    const key = (e) => {
      if (!['Escape', 'ArrowUp', 'ArrowDown', 'Enter'].includes(e.key)) return;
      e.preventDefault(); e.stopImmediatePropagation();
      if (e.type !== 'keydown') return;
      if (e.key === 'Escape') { stopPicker(); try { chrome.runtime.sendMessage({ to: 'panel', kind: 'pickstop' }).catch(() => {}); } catch { /* reloaded */ } }
      if (e.key === 'ArrowUp' && cur) { const p = up(cur); const n = p && (p.nodeType === 11 ? p.host : p); if (n && n.nodeType === 1 && n !== document.documentElement) { chain.push(cur); cur = n; paintHover(); } }
      if (e.key === 'ArrowDown' && chain.length) { cur = chain.pop(); paintHover(); }
      if (e.key === 'Enter' && cur) { send(pickInfo(cur), e.shiftKey); if (!e.shiftKey) stopPicker(); }
    };
    const redo = () => { if (!from) { cur = under(mouse.x, mouse.y); chain = []; paintHover(); } };
    pad.addEventListener('pointermove', move);
    pad.addEventListener('pointerdown', down);
    pad.addEventListener('pointerup', upp);
    for (const t of ['click', 'mousedown', 'mouseup', 'dblclick', 'contextmenu']) pad.addEventListener(t, (e) => { e.preventDefault(); e.stopPropagation(); });
    window.addEventListener('keydown', key, true);
    window.addEventListener('keyup', key, true);
    window.addEventListener('scroll', redo, true);
    try { window.focus(); } catch { /* fine */ }
    picker = { stop() {
      window.removeEventListener('keydown', key, true); window.removeEventListener('keyup', key, true); window.removeEventListener('scroll', redo, true);
      for (const n of [pad, hover, tip, help, area]) if (n) n.remove();
    } };
    return { ok: true, count };
  }
  function stopPicker() { if (picker) { picker.stop(); picker = null; } return { ok: true }; }

  function showPicks({ list = [] }) {
    if (!TOP) return { ok: true };
    for (const p of picks) p.box.remove();
    picks = [];
    if (!list.length && !ui.host) return { ok: true };
    openUi();
    for (const p of list) {
      const e = p.ref ? check(p.ref, p.doc).el : null;
      if (!e && !p.area) continue;
      const box = el('box'); if (!e) box.classList.add('soft');
      box.style.background = 'none';
      if (p.n) { const n = el('num'); n.textContent = p.n; box.append(n); }
      ui.layer.append(box);
      picks.push({ el: e && boxOf(e), area: p.area, box });
    }
    follow();
    return { ok: true };
  }

  // Numbers drawn on the controls, for a picture a seeing model can match with the list.
  let marks = [];
  function mark({ on }) {
    for (const m of marks) m.remove();
    marks = [];
    if (!on) { if (ui.layer) ui.layer.style.visibility = ''; return { ok: true }; }
    openUi();
    for (const n of [ui.frame, ui.ptr]) n.style.visibility = 'hidden';
    const refs = collect({ scope: 'screen' }).lines.filter((l) => l.k === 'ctl')
      .flatMap((l) => (l.parts ? l.parts.filter((p) => p.c).map((p) => p.t) : [l.t])).map((t) => Number(t.slice(1, t.indexOf(']'))));
    for (const ref of refs) {
      const e = elOf(ref);
      if (!e) continue;
      const r = e.getBoundingClientRect(), m = el('mark');
      m.textContent = ref;
      m.style.left = Math.min(Math.max(0, r.left), innerWidth - 26) + 'px';
      m.style.top = Math.max(0, r.top - 7) + 'px';
      ui.layer.append(m); marks.push(m);
    }
    return { ok: true };
  }
  function hide({ on }) {                 // everything of ours out of the way for a plain picture
    if (ui.host) ui.host.style.setProperty('visibility', on ? 'hidden' : 'visible', 'important');
    if (ui.frame && !on) for (const n of [ui.frame, ui.ptr]) n.style.visibility = '';
    return { ok: true };
  }
  function clear() {
    stopPicker(); closeBubble(); unring(); mark({ on: false });
    for (const p of picks) p.box.remove();
    picks = [];
    if (ui.host) { ui.host.remove(); ui.host = null; ui.layer = null; }
    return { ok: true };
  }

  const API = { snapshot, readPage, find, locate, clickHere, focusField, typeHere, readField, choose, keyHere, focused, listControls, plan, refind, stateNow, blanks, scroll, quiet, fill,
    show, pointAt, outline, unring, openBubble, sizeBubble, closeBubble, startPicker, stopPicker, showPicks, mark, hide, clear, ping: () => ({ doc: DOC, title: document.title, url: location.href }) };

  globalThis.__aiSuitePage = {
    call(name, args) {
      const a = args || {};
      if (typeof a.base === 'number') base = a.base;
      if (!Object.prototype.hasOwnProperty.call(API, name)) return { error: 'unknown ' + name };
      try { return API[name](a); } catch (e) { return { error: 'page', what: String((e && e.message) || e) }; }
    },
  };
})();
