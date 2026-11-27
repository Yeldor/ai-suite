/* AI host overlay (docs/gpu-sharing.md 7.5). The host's engine proxy adds this script to ComfyUI's page
   for the other computers that share this host's cards. It is self-contained: no libraries, one global
   (window.__aihostOverlay), and its look is sealed in a shadow root with "aihost-ov-" names, so ComfyUI's
   page and this one never restyle each other. Only the pill, its panel and the banners take clicks; the
   rest of the page is left to ComfyUI.

   It long-polls GET /__aihost/state on this page's own origin (the proxy answers it; the cookie is the
   pass), shows a pill at the top right ("RTX 5070 Ti · 2nd in line (about 5–15 min) · 1 saved", "Your turn
   · 14:52 [I'm done]"), banners for the host's notices, and a short chime on "your turn". Its buttons
   POST /__aihost/act {"action"} with the header X-AIHost: 1. Errors back off 2, 5, 10, then 30 s; a
   long-poll answered at once with nothing new (a host closing down) is asked again in 2, 5, then 15 s. While
   the page is hidden it keeps listening only if this person has a place in line or a turn (for up to
   30 minutes), else it stops after 2 minutes; it starts again when the page shows. A host without
   sharing (404) or a pass that isn't valid (401/403) removes the overlay. */
(function () {
  'use strict';
  if (window.__aihostOverlay) return;
  var NS = window.__aihostOverlay = {version: 1};
  var P = 'aihost-ov-';
  var BACKOFF = [2000, 5000, 10000, 30000], QUICK = [2000, 5000, 15000];
  var HIDDEN_IDLE = 2 * 60 * 1000, HIDDEN_MAX = 30 * 60 * 1000, POLL_GUARD = 40000;
  var TURN = ['ready', 'in_use', 'ending'];
  var st = null, rev = 0, skew = 0, fails = 0, lostSince = 0, first = true, quick = 0;
  var timer = 0, inflight = false, running = false, stopped = false, hiddenAt = 0, ctl = null;
  var tick = 0, mineWas = null, chimedAt = 0, open = false, cur = null, textEl = null, titleMark = '';
  // A click is never lost to a redraw: while a mouse button is down on the overlay, a new state waits
  // (later) and is drawn right after the click. A button that asks first stays asking across redraws.
  var down = 0, later = null, laterTimer = 0, ARMED = null;
  var compact = load('compact') === true;
  var leftMem = load('left');            // {card, at (host ms)} after this tab's own Leave, until in line again
  if (!leftMem || typeof leftMem !== 'object') leftMem = null;
  var seen = load('seen');
  if (!Array.isArray(seen)) seen = [];
  var root = null, shadow = null, pill = null, panel = null, banners = null;

  var CSS = [
    ':host{all:initial}',
    '[hidden]{display:none!important}',
    '.aihost-ov-wrap{position:fixed;top:52px;right:14px;z-index:2147483000;display:flex;flex-direction:column;',
    '  align-items:flex-end;gap:8px;width:min(380px,calc(100vw - 28px));pointer-events:none;',
    '  font:13px/1.45 "Segoe UI",system-ui,-apple-system,Roboto,sans-serif;color:var(--ink);text-align:left;',
    '  --bg:rgba(38,37,35,.96);--ink:#ecece9;--muted:#a6a29b;--line:#57534d;--acc:#d97757;--ok:#5fb87a;',
    '  --warn:#c9924e;--bad:#e0665f;--btn:#2f2e2b}',
    '@media (prefers-color-scheme: light){.aihost-ov-wrap{--bg:rgba(255,255,255,.97);--ink:#1f1e1d;--muted:#5f5b55;',
    '  --line:#cfcac1;--acc:#c4613f;--ok:#2f8a4f;--warn:#98681f;--bad:#c2413a;--btn:#f0eee9}}',
    '.aihost-ov-pill{pointer-events:auto;display:flex;align-items:center;gap:8px;background:var(--bg);',
    '  border:1px solid var(--line);border-radius:999px;padding:5px 6px 5px 11px;box-shadow:0 6px 22px rgba(0,0,0,.35);',
    '  max-width:100%;min-width:0;box-sizing:border-box}',
    '.aihost-ov-dot{width:9px;height:9px;border-radius:50%;background:var(--muted);flex-shrink:0}',
    '.aihost-ov-go .aihost-ov-dot{background:var(--ok)}',
    '.aihost-ov-wait .aihost-ov-dot{background:var(--acc)}',
    '.aihost-ov-warn .aihost-ov-dot{background:var(--warn)}',
    '.aihost-ov-bad .aihost-ov-dot{background:var(--bad)}',
    '.aihost-ov-text{white-space:nowrap;overflow:hidden;text-overflow:ellipsis;min-width:0;flex:0 1 auto;',
    '  background:none;border:0;color:inherit;font:inherit;padding:0;cursor:pointer;text-align:left}',
    '.aihost-ov-btn{font:inherit;font-size:12px;background:var(--btn);color:var(--ink);border:1px solid var(--line);',
    '  border-radius:999px;padding:3px 11px;cursor:pointer;white-space:nowrap;flex-shrink:0}',
    '.aihost-ov-btn:hover{border-color:var(--muted)}',
    '.aihost-ov-btn.aihost-ov-pri{background:var(--acc);border-color:var(--acc);color:#fff}',
    '.aihost-ov-btn.aihost-ov-armed{border-color:var(--bad);color:var(--bad);background:transparent}',
    '.aihost-ov-btn:disabled{opacity:.5;cursor:default}',
    '.aihost-ov-icon{border:0;background:transparent;color:var(--muted);font:inherit;font-size:13px;cursor:pointer;',
    '  padding:2px 6px;line-height:1;flex-shrink:0;border-radius:6px}',
    '.aihost-ov-icon:hover{color:var(--ink)}',
    '.aihost-ov-panel{pointer-events:auto;background:var(--bg);border:1px solid var(--line);border-radius:12px;',
    '  padding:10px 12px;box-shadow:0 8px 26px rgba(0,0,0,.35);width:100%;box-sizing:border-box}',
    '.aihost-ov-panel p{margin:0 0 8px}',
    '.aihost-ov-msg{border-left:3px solid var(--acc);padding-left:8px}',
    '.aihost-ov-msg b{display:block;font-size:11px;color:var(--muted);font-weight:600}',
    '.aihost-ov-note{color:var(--muted);font-size:12px}',
    '.aihost-ov-btns{display:flex;gap:6px;flex-wrap:wrap}',
    '.aihost-ov-banners{display:flex;flex-direction:column;gap:8px;align-items:flex-end;width:100%}',
    '.aihost-ov-banner{pointer-events:auto;position:relative;background:var(--bg);border:1px solid var(--line);',
    '  border-left:4px solid var(--acc);border-radius:10px;padding:9px 30px 9px 12px;width:100%;box-sizing:border-box;',
    '  box-shadow:0 8px 26px rgba(0,0,0,.4);animation:aihost-ov-in .2s ease-out}',
    '.aihost-ov-banner.aihost-ov-go{border-left-color:var(--ok)}',
    '.aihost-ov-banner.aihost-ov-warn{border-left-color:var(--warn)}',
    '.aihost-ov-banner.aihost-ov-bad{border-left-color:var(--bad)}',
    '.aihost-ov-banner.aihost-ov-idle{border-left-color:var(--muted)}',
    '.aihost-ov-banner .aihost-ov-btns{margin-top:7px}',
    '.aihost-ov-x{position:absolute;top:3px;right:4px;border:0;background:transparent;color:var(--muted);',
    '  font-size:18px;line-height:1;cursor:pointer;padding:3px 6px;border-radius:6px}',
    '.aihost-ov-x:hover{color:var(--ink)}',
    '.aihost-ov-wrap button:focus-visible{outline:2px solid var(--acc);outline-offset:1px}',
    '@keyframes aihost-ov-in{from{opacity:0;transform:translateY(-6px)}to{opacity:1;transform:none}}',
    '@media (prefers-reduced-motion: reduce){.aihost-ov-banner{animation:none}}'
  ].join('\n');

  // ------------------------------------------------------------------ small helpers
  function load(k) { try { return JSON.parse(sessionStorage.getItem(P + k)); } catch (e) { return null; } }
  function save(k, v) { try { sessionStorage.setItem(P + k, JSON.stringify(v)); } catch (e) {} }
  function el(tag, cls, text) {
    var e = document.createElement(tag);
    if (cls) e.className = cls.split(' ').map(function (c) { return P + c; }).join(' ');
    if (text != null) e.textContent = text;
    return e;
  }
  function button(cls, label, kind, action) {
    var b = el('button', cls, label);
    b.type = 'button';
    b.setAttribute('data-ov', kind);
    if (action) b.setAttribute('data-a', action);
    if (action && CONFIRM[action] && isArmed(action)) armLook(b, action);   // (still asking: keep asking)
    return b;
  }
  function nowS() { return Date.now() / 1000 + skew; }
  function secsLeft(t) { return Math.max(0, Math.round(Number(t) - nowS())); }
  function clock(t) { var s = secsLeft(t); return Math.floor(s / 60) + ':' + ('0' + (s % 60)).slice(-2); }
  function left(t) { var s = secsLeft(t); return s < 60 ? s + ' s left' : Math.ceil(s / 60) + ' min left'; }
  function ord(n) {
    n = Number(n) || 0;
    var s = ['th', 'st', 'nd', 'rd'], v = n % 100;
    return n + (s[(v - 20) % 10] || s[v] || s[0]);
  }
  function eta(e) {
    if (!e || e.length < 2 || e[0] == null || e[1] == null) return '';
    var a = Math.round(e[0]), b = Math.round(e[1]);
    if (b <= 0) return 'next';
    return a === b ? 'about ' + a + ' min' : 'about ' + a + '–' + b + ' min';
  }
  function shortName(n) {
    return String(n || '').replace(/\((TM|R)\)/g, '').replace(/^(NVIDIA\s+GeForce\s+|NVIDIA\s+|AMD\s+|Intel\s+)/, '').trim();
  }
  function whose(h) { return h && h.you ? 'Your' : ((h && h.name) || 'Someone') + '’s'; }
  // "the RTX 5070 Ti", or "the card" when the host gave no name (never "the the card").
  function theName(c) { var s = c ? shortName(c.name) : ''; return s ? 'the ' + s : 'the card'; }
  function cap(s) { return s.charAt(0).toUpperCase() + s.slice(1); }
  // The host's own words with the page's apostrophes ("isn’t", never "isn't" next to the page's "isn’t").
  function curly(s) { return String(s).replace(/'/g, '’'); }
  // The host's reason for a card that isn't working ("RTX 4050 disconnected"), unless it only says that.
  function errWhy(c) { return c && c.state === 'error' && c.why && !/^not working/i.test(String(c.why)) ? curly(c.why) : ''; }
  // "the owner is using it", or "the owner is gaming" when the owner lets people know (the host's why).
  function ownerWords(c) { return c.state === 'gaming' && /gaming/i.test(c.why || '') ? 'the owner is gaming' : 'the owner is using it'; }
  function plural(n, w) { return n + ' ' + w + (n === 1 ? '' : 's'); }

  function card() {
    if (!st || !st.cards || !st.cards.length) return null;
    for (var i = 0; i < st.cards.length; i++) if (st.cards[i] && st.cards[i].id === st.this_card) return st.cards[i];
    return st.this_card ? null : (st.cards.length === 1 ? st.cards[0] : null);
  }
  function myTicket(c) {
    var l = (c && c.line) || [];
    for (var i = 0; i < l.length; i++) if (l[i] && l[i].you) return l[i];
    return null;
  }
  function isMine(c) {
    if (!c) return false;
    var t = myTicket(c);
    return !!(c.holder && c.holder.you && TURN.indexOf(c.state) >= 0) || !!(t && t.state === 'ready');
  }
  function atStake() { var c = card(); return !!(c && (myTicket(c) || (c.holder && c.holder.you))); }
  // When this person's ready turn goes to the next person unless it starts (host clock, s), or 0.
  function readyUntil(c) {
    var h = c && c.holder, t = myTicket(c);
    return (h && h.you && (h.ready_by || h.ends_at)) || (t && (t.ready_by || t.expires_at)) || 0;
  }
  // This person's turn has started (a picture ran, or opening the page started it).
  function started() { var c = card(); return !!(c && c.holder && c.holder.you && c.holder.started && TURN.indexOf(c.state) >= 0); }
  function countsAsMe() { return !!(st && st.you && st.you.counts_as_me); }
  // "with 9 minutes still yours": the minutes of a turn still owed (their own line entry's saved_minutes;
  // a host that doesn't send it gives just "You're first when it's back").
  function savedMins(t) { var n = Math.round(Number(t && t.saved_minutes) || 0); return n > 0 ? n : 0; }
  function stillYours(t) { var n = savedMins(t); return n ? ', with ' + plural(n, 'minute') + ' still yours' : ''; }
  // A bumped person comes back first: the host says so with hand_back. Minutes still owed alone are not
  // that place at the front - after a missed hand-back they stay, the place goes. (An older host - no
  // "missed" on the person's own line entry - sends hand_back for any minutes owed: then the newest notice
  // about this person's turn being "missed" says the place is gone.)
  var TURN_KINDS = ['your_turn', 'resumed', 'missed', 'bumped'];
  function handBack(t, c) {
    if (!t || !(t.hand_back || t.state === 'bumped')) return false;
    return 'missed' in t || newestKind(c, TURN_KINDS) !== 'missed';
  }
  // The newest notice of those kinds on this card, or null; newestKind: its kind, or ''.
  function newestOf(c, kinds) {
    var ns = (st && st.notices) || [], best = null;
    for (var i = 0; i < ns.length; i++) {
      var n = ns[i];
      if (!n || kinds.indexOf(n.kind) < 0 || (n.card && c && n.card !== c.id)) continue;
      if (!best || (Number(n.at) || 0) >= (Number(best.at) || 0)) best = n;
    }
    return best;
  }
  function newestKind(c, kinds) { var n = newestOf(c, kinds); return n ? n.kind : ''; }
  // The newest notice about this person's place in the line on this card (kind), or ''.
  var LINE_KINDS = ['joined', 'left', 'removed', 'next_up', 'your_turn', 'resumed', 'turn_ended', 'missed', 'bumped'];
  function lastLineKind(c) { return newestKind(c, LINE_KINDS); }
  // The newest line notice says the owner ended this person's turn (End turn on the admin page: the host's
  // turn_ended with why "owner").
  function ownerEnded(c) { var n = newestOf(c, LINE_KINDS); return !!(n && n.kind === 'turn_ended' && n.why === 'owner'); }
  // Nobody new starts on the card for this person: the owner paused it (or everything), "Who can use my
  // cards" is Nobody, or it is Only my VIPs and this person isn't one. {pill: short words that fit the pill,
  // brief: shorter ones for a long card name, text: the host's own sentence (the card's why)}, or null. Also
  // while someone else's turn still runs (the card is then "in_use" with paused set), and from an older host
  // that shows such a card as "free".
  function offWhy(c) {
    if (!c) return null;
    var acc = st && st.access, notVip = !!(st && st.you && st.you.vip === false);
    var refused = acc === 'nobody' || (acc === 'vip_only' && notVip);
    if (c.state !== 'paused' && !c.paused && !(refused && (c.state === 'free' || (c.holder && !c.holder.you)))) return null;
    var host = st && st.host ? String(st.host) : 'The host';
    var w = c.state === 'paused' && c.why ? curly(String(c.why).trim().replace(/[.\s]+$/, '')) : '';
    if (!w || /^paused by the owner/i.test(w)) {
      if (w || (st && st.paused) || !refused) return {pill: 'paused by the owner', brief: 'paused', text: 'Paused by the owner.'};
      w = acc === 'nobody' ? host + ' isn’t sharing its cards right now' : 'Right now ' + host + ' shares its cards only with its VIPs';
    }
    var vips = /\bVIPs?\b/.test(w), not = /isn.t sharing|not sharing|not shared/i.test(w);
    var pill = vips ? 'VIPs only right now' : not ? 'not shared right now'
             : w.indexOf(host) === 0 ? w : w.charAt(0).toLowerCase() + w.slice(1);
    return {pill: pill, brief: vips ? 'VIPs only' : not ? 'not shared' : pill, text: w + '.'};
  }
  // Out of the line by their own Leave ('left'), the owner's Remove ('removed'), their own I'm done
  // ('done') or the owner's End turn ('ended'), else ''. The host says which with you_left ('leave' /
  // 'removed' / 'done' / 'ended'; a fresh tab knows too). An older host sends true, or false after the
  // owner's End turn (or 'done' for it): then the newest notice tells which - the owner's End turn is its
  // turn_ended with why "owner" -, and this tab also remembers its own Leave.
  var LEFT_WHY = {leave: 'left', left: 'left', removed: 'removed', done: 'done', ended: 'ended'};
  function outOfLine(c) {
    if (!c || myTicket(c) || (c.holder && c.holder.you)) return '';
    var k = lastLineKind(c), byOwner = ownerEnded(c);
    var why = typeof c.you_left === 'string' && c.you_left ? (LEFT_WHY[c.you_left] || 'left') : '';
    if (why) return why === 'done' && byOwner ? 'ended' : why;
    var mem = !!(leftMem && (!leftMem.card || leftMem.card === c.id));
    if (k === 'removed' && !(mem && leftMem.at > (lastAt(c, 'removed') || 0))) return 'removed';
    if (byOwner && !(mem && leftMem.at > (lastAt(c, 'turn_ended') || 0))) return 'ended';
    if (mem) return 'left';
    if (c.you_left === true) return k === 'turn_ended' ? 'done' : 'left';
    return '';
  }
  function lastAt(c, kind) {
    var ns = (st && st.notices) || [], at = 0;
    for (var i = 0; i < ns.length; i++) if (ns[i] && ns[i].kind === kind && (!ns[i].card || !c || ns[i].card === c.id)) at = Math.max(at, (Number(ns[i].at) || 0) * 1000);
    return at;
  }
  // The host's own notice that it stopped sharing (sharing switched off or the AI Suite closed): kind
  // card_paused marked closing (only the mark counts: a pause notice quotes the owner's message, whatever
  // words it has). Shown instead of "lost touch" afterwards.
  function closingNotice() {
    var ns = (st && st.notices) || [], best = null;
    for (var i = 0; i < ns.length; i++) {
      var n = ns[i];
      if (n && n.kind === 'card_paused' && n.closing === true)
        if (!best || (Number(n.at) || 0) >= (Number(best.at) || 0)) best = n;
    }
    return best;
  }
  // That notice in a state while the host still answers (under a minute old): it is going away now, so the
  // pill says so at once rather than after the next look fails.
  function freshBye() {
    var n = closingNotice();
    return n && (!st || typeof st.now !== 'number' || !Number(n.at) || st.now - Number(n.at) < 60) ? n : null;
  }
  // The line is starting the card's picture engine for this person's turn (the time to start waits).
  function starting(c) { return !!(c && c.holder && c.holder.you && c.holder.starting === true); }
  function startingText(c) { return 'Starting ' + theName(c) + '’s picture engine…'; }
  // The owner is taking the card back (Gaming, Use it now) and lets this person's last picture finish
  // first: then they are first when it's back. The host says so with holder.bumping (true, or the reason);
  // an older host doesn't, and the turn reads as ending. bumpWhy: 'given' when the owner gave the card to
  // someone else (Give turn now: this person is next after them), 'owner' for the others, else ''.
  function bumpWhy(h) {
    var b = h && h.bumping;
    if (b === 'given') return 'given';
    return b === true || /^(bumped|gaming|use_now|owner|take_all)$/.test(String(b || '')) ? 'owner' : '';
  }
  // Someone else's turn holds the card (offered, running, ending or finishing up - not one the owner is taking back
  // for himself): a person first when it's back is then simply next.
  function otherTurn(c) {
    var h = c && c.holder;
    return !!(h && !h.you && (TURN.indexOf(c.state) >= 0 || (c.state === 'draining' && bumpWhy(h) !== 'owner')));
  }
  // The card is away from the line now: the owner has it (also while he takes it back from someone), it isn't
  // working, or nobody new starts on it (paused, Nobody, Only my VIPs) - "when it's back".
  function awayNow(c) {
    if (!c) return false;
    if (['owner', 'gaming', 'error', 'paused', 'off'].indexOf(c.state) >= 0) return true;
    if (c.state === 'draining' && c.holder && !c.holder.you && bumpWhy(c.holder) === 'owner') return true;
    return !!offWhy(c);
  }
  function engineDown(c) { return !!(c && c.engine && c.engine.running === false); }
  // The turn's clock is paused (the host's holder.clock_paused): its picture engine is starting fresh after it
  // went away mid-turn, or the owner's own picture runs on the card. No countdown then. (An older host sends
  // clock_paused to the owner only: a turn that has started and whose engine is being started again is paused.)
  function clockPaused(h) {
    if (!h) return false;
    if ('clock_paused' in h) return h.clock_paused === true;
    return h.starting === true && !!h.started;
  }
  // The card stopped working during this person's turn (a card problem ends it, the time owed: they come back
  // first). The host's flag on the card (problem, or card_problem), or holder.bumping naming it; an older host
  // sends no flag: then the newest notice about this person's turn on the card is its card_problem, sent during
  // this turn. A host that sends the flag is trusted when it says false (Check again cleared it).
  var PROBLEM_KINDS = ['card_problem', 'your_turn', 'resumed', 'bumped', 'turn_ended', 'missed'];
  function problemNow(c) {
    if (!c) return false;
    var h = c.holder;
    // (the host's holder.problem_drain: this turn drains BECAUSE the card stopped working - not a turn already ending
    // for its own reason (End turn, I'm done, time up) when it dropped: that one isn't paused, nor owed time)
    if (h && h.you && 'problem_drain' in h) return h.problem_drain === true;
    if (h && /^(error|problem|card_problem|offline|blip)$/.test(String(h.bumping || ''))) return true;
    if (c.problem === true || (c.card_problem && c.card_problem !== false)) return true;
    if ('problem' in c || 'card_problem' in c) return false;
    var n = newestOf(c, PROBLEM_KINDS);
    return !!(n && n.kind === 'card_problem' && (!h || !h.started || (Number(n.at) || 0) >= Number(h.started) - 5));
  }
  // Why a place in line has no estimate while the card itself is fine: the host's reason on the line entry
  // (no_eta: a word - away, parked, blocked, kept_out, chat_only, other_card; the card's own gaming, owner, error,
  // paused are said elsewhere - or its own sentence); an
  // older host sends none: then what the page can tell - away, missed a turn and kept (parked), the owner paused
  // this computer's use (blocked), it may not make pictures (can_use), or ("one card each") its turn on another
  // card runs. {pill: short words, text: the sentence for the panel}, or null.
  function blockedNow() {
    var b = st && st.you ? st.you.blocked_until : null;
    return b === 'manual' || b === true || (typeof b === 'number' && b > nowS());
  }
  function otherCard(c) {
    var cs = (st && st.cards) || [];
    for (var i = 0; i < cs.length; i++) {
      var o = cs[i];
      if (o && c && o.id !== c.id && o.holder && o.holder.you && TURN.indexOf(o.state) >= 0) return o;
    }
    return null;
  }
  function sentence(s) { s = String(s).trim(); return /[.!?…”"]$/.test(s) ? s : s + '.'; }
  function noEtaWhy(c, t) {
    if (!t || eta(t.eta)) return null;
    var r = t.no_eta || t.eta_why || t.no_eta_why || t.eta_reason || '';
    if (typeof r === 'string' && /\s/.test(r.trim())) return {pill: 'no estimate', text: curly(sentence(r))};
    var code = typeof r === 'string' ? r.trim().toLowerCase() : '';
    var cu = st && st.you ? st.you.can_use : null;
    if (!code) code = t.state === 'away' ? 'away' : t.parked ? 'parked' : blockedNow() ? 'blocked'
      : (cu && cu !== 'both' && cu !== 'pictures') ? 'can_use' : otherCard(c) ? 'other_card' : '';
    var host = st && st.host ? String(st.host) : 'the host';
    switch (code) {
      case '': case 'owner': case 'gaming': case 'paused': case 'error': return null;
      case 'away': return {pill: 'away', text: 'No estimate while you’re away. Your place is kept until you’re back.'};
      case 'parked': case 'missed': return {pill: 'missed your turn', text: 'You missed your turn. Your place is kept for when you’re back.'};
      case 'blocked': {
        var b = st && st.you ? st.you.blocked_until : null;
        var at = typeof b === 'number' && b - nowS() < 300 * 86400
          ? ' until ' + new Date((b - skew) * 1000).toLocaleTimeString([], {hour: 'numeric', minute: '2-digit'}) : ' for now';
        return {pill: 'paused for you', text: 'The owner paused your use' + at + '. Your place is kept.'};
      }
      case 'can_use': case 'chat_only': case 'pictures_off':
        return {pill: cu === 'chat' ? 'chat only for you' : 'not for you right now',
                text: (cu === 'chat' ? 'The owner has set this computer to use only chat on ' + host + '.'
                                     : 'The owner has turned off this computer’s use of ' + host + '.') + ' Your place is kept.'};
      case 'other_card': case 'one_card': case 'one_card_each': {
        var o = otherCard(c), on = o ? shortName(o.name) : '';
        return {pill: 'after your other turn',
                text: 'No estimate while your turn on ' + (on ? 'the ' + on : 'your other card') + ' runs (one card at a time). Your place is kept.'};
      }
      case 'kept_out': case 'vip_only': return {pill: 'VIPs only right now', text: 'Right now ' + host + ' shares its cards only with its VIPs.'};
      case 'nobody': return {pill: 'not shared right now', text: host + ' isn’t sharing its cards right now.'};
    }
    return {pill: 'no estimate', text: 'No estimate for now. Your place is kept.'};
  }
  // A place the card can't go to now - the host's no_eta for this person (away, parked, blocked, kept out, chat only, the
  // other card), Only my VIPs keeping them out, Nobody while someone else's turn still has the card, or what the page can
  // tell (blocked, away, parked, any other reason it has no estimate) -: never "you're next" nor "first when it's back";
  // the reason, then the place. (The card's own state - the owner has it, paused, not working, Nobody with no turn left
  // on it - isn't one: that is "when it's back".)
  var CANT = /^(away|parked|missed|blocked|kept_out|vip_only|chat_only|can_use|pictures_off|other_card|one_card|one_card_each)$/;
  function cantTake(c, t) {
    if (!t) return false;
    var r = t.no_eta || t.eta_why || t.no_eta_why || t.eta_reason || '';
    var code = typeof r === 'string' ? r.trim().toLowerCase() : '';
    if (CANT.test(code)) return true;
    var acc = st && st.access;
    if (((acc === 'nobody' || code === 'nobody') && otherTurn(c)) || (acc === 'vip_only' && st.you && st.you.vip === false)) return true;
    if (blockedNow() || (!code && (t.state === 'away' || t.parked === true))) return true;
    return !eta(t.eta) && !!noEtaWhy(c, t);
  }
  // Where this person comes back once their own turn has drained (the owner took the card - Gaming, Use it now, Give
  // turn now - or it stopped working): the host's holder.back_position (1 + the older hand-backs ahead; the person
  // given the card not counted), else - an older host - 1 + the hand-backs already in the line (paused before them).
  function backPos(h, c) {
    var n = Number(h && h.back_position);
    if (h && h.back_position != null && isFinite(n) && n >= 1) return Math.floor(n);
    return 1 + ((c && c.line) || []).filter(function (x) { return x && !x.you && x.hand_back === true; }).length;
  }
  // After a restart of the host the card waits a few minutes for the person whose turn (or place at the
  // front) it was, until they're back: a newer host shows it "ready" for them with holder.away (or
  // restored) - or with their own place first in line, away and first when it's back -, an older one shows
  // the card "free" with that place first while others wait. {name} (null when names are hidden), or null.
  function waitsFor(c) {
    if (!c) return null;
    var h = c.holder, l = c.line || [], f = l[0];
    var away = !!(f && !f.you && f.state === 'away' && f.hand_back && !f.parked);
    if (h && !h.you && c.state === 'ready' && !h.started
        && (h.away === true || h.restored === true || (away && h.kind === 'hand_back' && (f.name || null) === (h.name || null))))
      return {name: h.name || null};
    if (c.state === 'free' && !h && away && l.length >= 2) return {name: f.name || null};
    return null;
  }

  // ------------------------------------------------------------------ what the pill says
  // {tone, text(), forms:[text()…], short(), ends, btns:[[label, action, primary]], more:[[label, action]], note}
  // forms: the pill's words, longest first - the first that fits the pill is shown (fitPill measures it once
  // drawn); each next one leaves a little more out, and the panel (note) always says it all. text: forms[0].
  function model() {
    var c = card();
    if (!c) return null;
    var nm = shortName(c.name) || 'This card', the = theName(c), h = c.holder || null, t = myTicket(c), n = (c.line || []).length;
    var m = {tone: 'idle', ends: 0, btns: [], more: [], note: '', fit: 0};
    // (s: the words, or a list of them longest first; sh: the small pill's words, else the shortest)
    var fixed = function (s, sh) {
      var l = [].concat(s).filter(function (x, i, a) { return x && a.indexOf(x) === i; });
      m.forms = l.map(function (x) { return function () { return x; }; });
      m.text = m.forms[0];
      m.short = function () { return sh || l[l.length - 1]; };
    };
    // (the same for words that change every second: a list of functions)
    var live = function (fs, sh) { m.forms = fs; m.text = fs[0]; m.short = sh; };
    var saved = t && Number(t.saved) > 0 ? ' · ' + t.saved + ' saved' : '';
    var why = errWhy(c);
    var bye = fails ? closingNotice() : freshBye();
    if (bye) {
      // (the host says it stopped sharing - and then goes away: say that, not "lost touch")
      var hn = st.host ? String(st.host) : 'the host';
      m.tone = 'warn';
      fixed([nm + ' · ' + hn + ' stopped sharing for now', cap(hn) + ' stopped sharing for now', nm + ' · sharing stopped for now',
             'Sharing stopped for now'], 'Stopped sharing');
      m.note = bye.text ? curly(bye.text) : '';
      return m;
    }
    if (fails && lostSince && Date.now() - lostSince > 60000) {
      fixed([nm + ' · lost touch with the host, still trying', nm + ' · lost touch with the host', 'Lost touch with the host'], 'Lost touch');
      m.tone = 'bad';
      return m;
    }
    // A computer that counts as the owner never waits: no place in line and no line buttons.
    if (countsAsMe()) {
      if (c.state === 'error') {
        m.tone = 'bad'; fixed([nm + ' · not working right now', nm + ' · not working', 'Not working'], 'Not working');
        m.btns.push(['Check again', 'check_again', false]);
        m.note = why || 'The card isn’t working right now.';
      } else if (c.state === 'off') {
        fixed([nm + ' · not shared right now', nm + ' · not shared', 'Not shared'], 'Not shared');
      } else {
        m.tone = 'go'; fixed([nm + ' · goes first (counts as the owner)', nm + ' · goes first', 'Goes first'], 'Goes first');
        m.note = 'This computer counts as the owner: its pictures start right away, and it never waits in line.';
      }
      return m;
    }
    if (h && h.you && TURN.indexOf(c.state) >= 0 || (t && t.state === 'ready')) {
      if (c.state === 'ready' || (t && t.state === 'ready')) {
        if (starting(c)) {
          // (the line is starting its picture engine for this turn: no "Start within" countdown meanwhile)
          // ("It's your turn! Starting the RTX 5070 Ti…": short enough for the 380 px pill)
          m.tone = 'go';
          fixed(['It’s your turn! Starting ' + the + '…', 'It’s your turn! Starting…'], 'Your turn');
          m.note = 'Starting ' + the + '’s picture engine. Nothing counts down until it’s running. Then run a picture to start your turn.';
          return m;
        }
        var until = readyUntil(c);
        var within = function () { return until ? ' Start within ' + clock(until) : ''; };
        m.tone = 'go'; m.ends = until;
        live([function () { return 'It’s your turn on ' + the + '!' + within(); },
              function () { return 'It’s your turn!' + within(); }], function () { return 'Your turn'; });
        m.note = 'Run a picture to start your turn' + (until ? ', or it goes to the next person.' : '.');
        return m;
      }
      if (clockPaused(h)) {
        // (the turn's clock is paused: no countdown - its picture engine is starting fresh after it went away
        // mid-turn, or the owner's own picture runs on the card)
        var fresh = engineDown(c) || h.restarting === true || h.starting === true;
        m.tone = 'go';
        fixed(fresh ? ['Your turn · starting fresh — your clock is paused', 'Starting fresh — your clock is paused',
                       'Starting fresh · clock paused', 'Clock paused']
                    : ['Your turn · your clock is paused', 'Your turn · clock paused', 'Clock paused'], 'Your turn');
        m.btns.push(['I’m done', 'done', true]);
        m.note = fresh ? 'Starting fresh — your clock is paused. ' + cap(the) + '’s picture engine is starting again; your time waits until it’s running.'
                       : 'Your clock is paused while the owner’s picture runs.';
        return m;
      }
      m.tone = c.state === 'ending' || h.ending ? 'warn' : 'go';
      if (h.ends_at) m.ends = h.ends_at;
      live([function () { return h.ends_at ? 'Your turn · ' + clock(h.ends_at) : 'Your turn · no time limit for now'; },
            function () { return h.ends_at ? 'Your turn ' + clock(h.ends_at) : 'Your turn'; }],
           function () { return h.ends_at ? 'Your turn ' + clock(h.ends_at) : 'Your turn'; });
      m.btns.push(['I’m done', 'done', true]);
      m.note = n ? (n === 1 ? '1 person is waiting for this card.' : n + ' people are waiting for this card.')
                 : 'There’s no time limit while nobody is waiting.';
      return m;
    }
    if (h && h.you && c.state === 'draining') {
      // (a turn that never started is going back too - its engine didn't start, the owner took the card -:
      // no "last picture" then. The owner taking the card back - Gaming, Use it now - lets the last picture
      // finish first (holder.bumping): then the person is first when it's back.)
      // (The owner gave the card to someone else - Give turn now -: this person is next after them. The
      // pill names the card where it fits: "The owner needs the RTX 5070 Ti · finishing up" in the 380 px pill.)
      var lastPic = h.started ? 'finishing your last picture' : 'finishing up', bw = bumpWhy(h);
      var lastNote = h.started ? 'Your last picture finishes first, then you’re' : 'You’re';
      // (older hand-backs come back before this one: "2nd in line after them" / "2nd in line when it's back")
      var bk = backPos(h, c), whenBack = bk > 1 ? ord(bk) + ' in line when it’s back' : 'first when it’s back';
      m.tone = 'warn';
      if (bw === 'given') {
        fixed(['The owner gave ' + the + ' to someone else · ' + lastPic, 'The owner gave ' + the + ' to someone else · finishing up',
               'The owner gave it to someone else · ' + lastPic, 'Given to someone else · ' + lastPic, 'Given to someone else · finishing up',
               cap(lastPic), 'Finishing up'], 'Finishing up');
        m.note = 'The owner gave ' + the + ' to someone else. ' + lastNote + (bk > 1 ? ' ' + ord(bk) + ' in line after them.' : ' next.');
      } else if (bw) {
        fixed(['The owner needs ' + the + ' · ' + lastPic, 'The owner needs ' + the + ' · finishing up', 'The owner needs it · ' + lastPic,
               'The owner needs it · finishing up', cap(lastPic), 'Finishing up'], 'Finishing up');
        m.note = 'The owner needs ' + the + '. ' + lastNote + ' ' + whenBack + '.';
      } else if (problemNow(c)) {
        // (the card stopped working during this turn: it is paused, its time owed - not "Your turn is over")
        m.tone = 'bad';
        fixed(['The card stopped working — your turn is paused; time is owed', nm + ' stopped working · your turn is paused',
               'Stopped working · your turn is paused', 'Stopped working · turn paused', 'Turn paused'], 'Turn paused');
        m.btns.push(['Check again', 'check_again', false]);
        m.note = 'The card stopped working — your turn is paused; time is owed. You’re ' + whenBack + '.';
      } else fixed(h.started ? ['Your turn is over · finishing your last picture', 'Finishing your last picture', 'Finishing up']
                             : ['Your turn is ending · finishing up', 'Finishing up'], 'Finishing up');
      return m;
    }
    if (t) {
      var pos = ord(t.position), e = eta(t.eta), off = offWhy(c);
      m.tone = 'wait';
      m.more.push(['Leave the line', 'leave']);
      if (Number(t.position) < n) m.more.push(['Let the next person go first', 'let_next_go']);
      // (a bumped person: "…you're first when it's back · 9 min still yours"; minutes still owed without that
      // place - after a missed hand-back - are said with the place: "…1st in line (0–20 min) · 9 min still
      // yours". The panel says them in full: "…, with 9 minutes still yours.")
      // (a hand-back that isn't 1st - two turns paused, a given turn's person bumped too - is "2nd in line when
      // it's back"; behind someone while the card is with the line, its minutes go with the place, as owed ones)
      var p1 = Number(t.position) === 1, hb = handBack(t, c) && (p1 || awayNow(c));
      var owed = stillYours(t), sm = savedMins(t), sv = Number(t.saved) || 0;
      var mins = sm ? ' · ' + sm + ' min still yours' : '';
      var you = ' · you’re ' + pos + ' in line', at = ' · ' + pos + ' in line';
      // (a place the card can't go to now - blocked, kept out, parked, away, chat only, the other card, no estimate for
      // a reason of theirs -: never "you're next" nor "first when it's back", also while someone else's turn runs; the
      // no-estimate words below say why, then the place)
      var nw0 = e ? null : noEtaWhy(c, t), stuck = cantTake(c, t);
      // (first when it's back - unless someone else's turn has the card meanwhile, the owner gave it to them, or the
      // card is back with the line already - free, about to be offered -: then the first place in line is simply next)
      var hbNext = hb && p1 && !stuck && !off && (otherTurn(c) || !awayNow(c));
      var backNote = hb ? (stuck ? 'You’re ' + pos + ' in line' : !p1 ? 'You’re ' + pos + ' in line when it’s back'
                           : hbNext ? 'You’re next' : 'You’re first when it’s back') + owed + '.' : '';
      // (the card waits for the person whose turn it was before the host restarted, until they're back)
      var wf = waitsFor(c), wfName = wf ? wf.name || 'someone' : '';
      var wfNote = wf ? 'The card waits a few minutes for ' + wfName + ' to come back, then it goes to the next person.' : '';
      if (c.state === 'owner' || c.state === 'gaming') {
        var ow = nm + ' · ' + ownerWords(c), ob = nm + ' · the owner has it';
        m.tone = 'warn';
        fixed([ow + you + mins + saved, ow + at + mins + saved, ow + at + mins, ow + you, ow + at, ob + at, ow, ob, 'The owner has it' + at],
              pos + ' in line');
        // (the place in line in the panel too: a narrow pill leaves it out)
        m.note = 'No estimate while the owner has it. ' + (backNote || 'You’re ' + pos + ' in line.');
      } else if (c.state === 'error') {
        // (the place in line before the card's name: "Not working · 1st in line" where the name doesn't fit)
        var nw = nm + ' · not working right now', nw2 = nm + ' · not working';
        m.tone = 'bad';
        fixed([nw + you + mins, nw2 + at + mins, nw + you, nw2 + at, 'Not working' + at, nw, nw2, 'Not working'], pos + ' in line');
        m.btns.push(['Check again', 'check_again', false]);
        m.note = (why || 'The card isn’t working right now.') + ' ' + (backNote || 'You’re ' + pos + ' in line, and your place is kept.');
      } else if (off) {
        // (paused, Nobody, or Only my VIPs for someone who isn't one: short words on the pill, the host's own
        // in the panel - also while someone else's turn still runs)
        var of = nm + ' · ' + off.pill, of2 = nm + ' · ' + off.brief;
        m.tone = 'warn';
        fixed([of + you + mins + saved, of + at + mins + saved, of + at + mins, of2 + at + mins, of + you, of + at, of2 + at, of, of2,
               cap(off.brief) + at], pos + ' in line');
        m.note = off.text + ' Your place in line is kept. ' + (backNote || 'You’re ' + pos + ' in line.');
      } else if (hbNext) {
        // (not "Rae's turn" while the card is only held for Rae after a restart: it waits for them to come back)
        var nx2 = nm + ' · you’re next', nx = otherTurn(c) && !wf ? nm + ' · ' + whose(h) + ' turn · you’re next' : nx2;
        fixed([nx + mins + saved, nx2 + mins + saved, nx + mins, nx2 + mins, nx, nx2, 'You’re next' + mins, 'You’re next'], 'You’re next');
      } else if (hb && p1 && !stuck) {
        // (the "first when it's back" words only for the 1st place)
        var fb = nm + ' · you’re first when it’s back', fb2 = nm + ' · first when it’s back';
        fixed([fb + mins + saved, fb2 + mins + saved, fb2 + mins, fb, fb2, 'First when it’s back' + mins, 'First when it’s back'], '1st in line');
      } else if (p1 && !stuck && !nw0 && h && (c.state === 'in_use' || c.state === 'ending') && clockPaused(h)) {
        // (the turn's clock is paused - its engine starting fresh, the owner's picture running -: no countdown)
        var nxp = nm + ' · ' + whose(h) + ' turn · clock paused · you’re next', nxp2 = nm + ' · ' + whose(h) + ' turn · you’re next';
        fixed([nxp + saved, nxp, nxp2, nm + ' · you’re next', 'You’re next'], 'You’re next');
        m.note = whose(h) + ' turn has its clock paused for now. You’re next.';
      } else if (p1 && !stuck && !nw0 && h && (c.state === 'in_use' || c.state === 'ending') && h.ends_at) {
        var turnOf = function () { return nm + ' · ' + whose(h) + ' turn · ' + left(h.ends_at); };
        m.ends = h.ends_at;
        live([function () { return turnOf() + ' · you’re next' + saved; }, function () { return turnOf() + ' · you’re next'; },
              function () { return nm + ' · ' + whose(h) + ' turn · you’re next'; }, function () { return nm + ' · you’re next'; },
              function () { return 'You’re next'; }],
             function () { return 'You’re next'; });
      } else {
        var pl = nm + ' · ' + pos + ' in line', ef = e ? ' (' + e + ')' : '', es = e ? ' (' + e.replace(/^about /, '') + ')' : '';
        var hf = wf ? [nm + ' · held for ' + wfName + you + saved, nm + ' · held for ' + wfName + at] : [];
        // (no estimate while the card itself is fine: why, in short words - the panel says it in full; minutes still
        // owed stay in the pill before it)
        var nw = nw0, nwp = nw ? ' · ' + nw.pill : '';
        var nwf = !nw ? [] : sm ? [pl + nwp + mins + saved, pl + nwp + mins] : [pl + nwp + saved, pl + nwp, pos + ' in line' + nwp];
        fixed(hf.concat(nwf).concat(sm ? [pl + es + mins + saved, pl + es + mins, pl + mins + saved, pl + mins, pl + es, pl, pos + ' in line' + mins]
                           : [pl + ef + saved, pl + es + saved, pl + ef, pl + es, pl + saved, pl]).concat([pos + ' in line']), pos + ' in line');
        if (nw) m.note = nw.text + ' ' + (hb ? backNote + ' ' : '') + (wfNote ? wfNote + ' ' : '') + (sv > 0
          ? (sv === 1 ? 'Your saved picture starts by itself' : 'Your ' + sv + ' saved pictures start by themselves') + ' on your turn.'
          : 'You can set up a picture while you wait. When you press Run it is saved and starts by itself on your turn.');
      }
      if (!m.note) m.note = (hb ? backNote + ' ' : '') + (wfNote ? wfNote + ' ' : '') + (sv > 0
        ? (sv === 1 ? 'Your saved picture starts by itself' : 'Your ' + sv + ' saved pictures start by themselves') + ' on your turn.'
        : 'You can set up a picture while you wait. When you press Run it is saved and starts by itself on your turn.');
      // (minutes still owed without the place at the front: the panel says them in full - the pill is short)
      if (sm && !hb) m.note = cap(plural(sm, 'minute')) + ' of your turn ' + (sm === 1 ? 'is' : 'are') + ' still yours. ' + m.note;
      // (saved pictures the pill leaves out - the owner has the card, Gaming, paused, kept out, not working -:
      // the panel says how many)
      if (sv > 0 && !/saved picture/.test(m.note))
        m.note += ' ' + (sv === 1 ? 'Your saved picture starts by itself on your turn.'
                                  : 'Your ' + sv + ' saved pictures start by themselves on your turn.');
      return m;
    }
    // Not in line and not their turn. After their own Leave or the owner's Remove, a Run is refused until
    // they get back in line, so a free card isn't offered as "yours". (The owner's End turn: "The owner
    // ended your turn on the RTX 5070 Ti.")
    var out = outOfLine(c);
    var outNote = out === 'removed' ? 'The owner took you out of the line. Get back in line to run pictures.'
                : out === 'done' ? 'Your turn is over. Get back in line to run pictures.'
                : out === 'ended' ? 'The owner ended your turn on ' + the + '. Get back in line to run pictures.'
                : out ? 'You left the line. Get back in line to run pictures.' : '';
    // (paused, Nobody, or Only my VIPs for someone who isn't one - an older host shows that card as "free")
    var off2 = c.state === 'error' ? null : offWhy(c);
    if (off2 && (c.state === 'paused' || c.state === 'free')) {
      m.tone = 'warn';
      fixed([nm + ' · ' + off2.pill, nm + ' · ' + off2.brief, cap(off2.brief)], 'Paused');
      m.note = off2.text;
      return m;
    }
    // (after a restart of the host the card waits for the person whose turn it was until they're back: not
    // free - "held for Lina" -, nor "Lina's turn" while it waits)
    var wf2 = waitsFor(c), held = wf2 ? 'held for ' + (wf2.name || 'someone') : '';
    var heldNote = wf2 ? 'The card waits a few minutes for ' + (wf2.name || 'someone') + ' to come back, then it goes to the next person.' : '';
    // (back in line after their own Leave, the owner's Remove or End turn: "Get back in line", as the waiting
    // page and the banners say it)
    var inLine = out ? 'Get back in line' : 'Get in line';
    if (c.state === 'free' && out) {
      var ow2 = {removed: ['the owner took you out of the line', 'The owner took you out of the line', 'Out of the line'],
                 done: ['your turn is over', 'Your turn is over', 'Turn over'],
                 ended: ['the owner ended your turn', 'The owner ended your turn', 'Turn ended']}[out]
                || ['you left the line', 'You left the line', 'Left the line'];
      fixed([nm + ' · ' + (held || 'free') + ' · ' + ow2[0], ow2[1], ow2[2]], 'Not in line');
      m.btns.push(['Get back in line', 'rejoin', false]);
      m.note = outNote + (heldNote ? ' ' + heldNote : '');
      return m;
    }
    if (wf2) {
      m.tone = 'wait';
      fixed([nm + ' · ' + held, nm + ' · held', 'Held'], 'Held');
      m.btns.push([inLine, 'rejoin', false]);
      m.note = off2 ? off2.text : heldNote + (outNote ? ' ' + outNote : '');
      return m;
    }
    if (c.state === 'free') { m.tone = 'go'; fixed([nm + ' · free', 'Free'], 'Free'); m.note = 'Run a picture and the card is yours.'; return m; }
    if (c.state === 'owner' || c.state === 'gaming') {
      m.tone = 'warn'; fixed([nm + ' · ' + ownerWords(c), nm + ' · the owner has it', 'The owner has it'], 'In use');
      m.btns.push([inLine, 'rejoin', false]);
      m.note = outNote;
      return m;
    }
    if (c.state === 'paused') { m.tone = 'warn'; fixed([nm + ' · paused by the owner', nm + ' · paused', 'Paused'], 'Paused'); return m; }
    if (c.state === 'error') {
      m.tone = 'bad'; fixed([nm + ' · not working right now', nm + ' · not working', 'Not working right now', 'Not working'], 'Not working');
      m.btns.push(['Check again', 'check_again', false]);
      m.note = why || 'The card isn’t working right now.';
      return m;
    }
    if (c.state === 'off') { fixed([nm + ' · not shared right now', nm + ' · not shared', 'Not shared'], 'Not shared'); return m; }
    if (h && (TURN.indexOf(c.state) >= 0 || c.state === 'draining')) {
      var turnW = nm + ' · ' + whose(h) + ' turn';
      m.tone = 'wait';
      if (h.ends_at && c.state !== 'draining' && c.state !== 'ready' && !clockPaused(h)) {
        m.ends = h.ends_at;
        live([function () { return turnW + ' · ' + left(h.ends_at); }, function () { return turnW; },
              function () { return nm + ' · in use'; }, function () { return 'In use'; }], function () { return 'In use'; });
      } else if (clockPaused(h) && c.state !== 'draining' && c.state !== 'ready') {
        // (its clock is paused - its engine starting fresh, the owner's picture running -: no countdown)
        fixed([turnW + ' · clock paused', turnW, nm + ' · in use', 'In use'], 'In use');
      } else fixed([turnW, nm + ' · in use', 'In use'], 'In use');
      m.btns.push([inLine, 'rejoin', false]);
      m.note = off2 ? off2.text : outNote;
      return m;
    }
    fixed(nm);
    return m;
  }

  // ------------------------------------------------------------------ drawing
  function mount() {
    if (!root) {
      root = document.createElement('div');
      root.id = P + 'root';
      shadow = root.attachShadow ? root.attachShadow({mode: 'open'}) : root;
      var s = document.createElement('style');
      s.textContent = CSS;
      shadow.appendChild(s);
      var wrap = el('div', 'wrap');
      pill = el('div', 'pill');
      pill.setAttribute('role', 'status');
      pill.setAttribute('aria-live', 'polite');
      panel = el('div', 'panel');
      panel.hidden = true;
      banners = el('div', 'banners');
      wrap.appendChild(pill);
      wrap.appendChild(panel);
      wrap.appendChild(banners);
      shadow.appendChild(wrap);
      shadow.addEventListener('click', onClick);
      shadow.addEventListener('pointerdown', function () { down = Date.now(); }, true);
    }
    if (!root.isConnected) (document.body || document.documentElement).appendChild(root);
  }
  function render() {
    if (stopped) return;
    mount();
    cur = model();
    stopTick();
    if (!cur) { pill.hidden = true; panel.hidden = true; return; }
    pill.hidden = false;
    pill.className = P + 'pill ' + P + cur.tone;
    pill.textContent = '';
    pill.appendChild(el('span', 'dot'));
    textEl = button('text', compact ? cur.short() : cur.text(), compact ? 'expand' : 'panel');
    textEl.title = compact ? 'Show more' : 'Details';
    textEl.setAttribute('aria-expanded', open && !compact ? 'true' : 'false');
    pill.appendChild(textEl);
    if (!compact) cur.btns.forEach(function (b) { pill.appendChild(button('btn' + (b[2] ? ' pri' : ''), b[0], 'act', b[1])); });
    var mini = button('icon', compact ? '◂' : '–', compact ? 'expand' : 'min');
    mini.title = compact ? 'Show more' : 'Make smaller';
    mini.setAttribute('aria-label', mini.title);
    pill.appendChild(mini);
    fitPill();
    drawPanel();
    updateLive();
    startTick();
  }
  function drawPanel() {
    panel.textContent = '';
    if (!open || compact || !cur) { panel.hidden = true; return; }
    var msg = st && st.message ? String(st.message) : '';
    if (msg) {
      var p = el('p', 'msg');
      p.appendChild(el('b', '', 'Message from the owner'));
      p.appendChild(document.createTextNode(msg));
      panel.appendChild(p);
    }
    if (cur.note) panel.appendChild(el('p', 'note', cur.note));
    if (cur.more.length) {
      var bb = el('div', 'btns');
      cur.more.forEach(function (b) { bb.appendChild(button('btn', b[0], 'act', b[1])); });
      panel.appendChild(bb);
    }
    panel.hidden = !panel.firstChild;
  }
  function startTick() {
    if (!cur || !cur.ends || document.hidden || tick) return;
    tick = setInterval(function () {
      if (!cur || !textEl) return stopTick();
      fitPill();
      updateLive();
    }, 1000);
  }
  function stopTick() { if (tick) { clearInterval(tick); tick = 0; } }
  // The pill shows the longest of its words that fits (cur.forms, longest first; the last one is shown even
  // if it is still cut): every pill fits its box, whatever the card's name or the page's width. A ticking
  // pill keeps the form it has (cur.fit) and only steps on to a shorter one, so it never jumps back and
  // forth. The small pill shows its short words.
  function fitPill() {
    if (!cur || !textEl) return;
    if (compact) { textEl.textContent = cur.short(); return; }
    var fs = cur.forms && cur.forms.length ? cur.forms : [cur.text], i = Math.min(cur.fit || 0, fs.length - 1);
    textEl.textContent = fs[i]();
    while (i < fs.length - 1 && textEl.scrollWidth > textEl.clientWidth) textEl.textContent = fs[++i]();
    cur.fit = i;
  }
  // The window got narrower or wider (the pill is min(380 px, the window less 28 px)): fit the words again,
  // longest first - once per frame, and only when the window's size changes.
  var refit = 0;
  window.addEventListener('resize', function () {
    if (refit || stopped || !cur || !textEl) return;
    refit = requestAnimationFrame(function () { refit = 0; if (cur && !stopped) { cur.fit = 0; fitPill(); } });
  });

  // ------------------------------------------------------------------ banners and the chime
  var TONE = {your_turn: 'go', resumed: 'go', next_up: 'wait', joined: 'wait', moved: 'wait', time_added: 'go',
              turn_ending: 'warn', turn_ended: 'idle', bumped: 'warn',
              card_paused: 'warn', card_resumed: 'go', removed: 'idle', missed: 'warn', saved_failed: 'bad',
              card_problem: 'bad', pass_ending: 'warn', booking_soon: 'wait', job_done: 'go', message: 'wait',
              ok: 'go', error: 'bad'};
  var STICKY = {your_turn: 1, resumed: 1, turn_ended: 1, bumped: 1, card_paused: 1, removed: 1, card_problem: 1, saved_failed: 1};
  // "It's your turn … Start within 2:00" (your_turn) and "The card's back — your turn continues … Start
  // within 2:00" (resumed, after the owner gave the card back) say the same thing: the turn is ready.
  var READY_KINDS = {your_turn: 1, resumed: 1};
  // Banners about waiting that are old news once it's this person's turn.
  var WAITING_KINDS = {joined: 1, next_up: 1, bumped: 1, card_paused: 1, moved: 1};
  function noticeText(n) {
    // (the host's words with the page's apostrophes; the owner's own message is shown as he typed it)
    if (n.text) return n.kind === 'message' ? String(n.text) : curly(n.text);
    var c = card(), the = theName(c), sv = Number(n.saved) || 0;
    switch (n.kind) {
      case 'your_turn': return 'It’s your turn on ' + the + '!';
      case 'next_up': return 'You’re next on ' + the + '.';
      case 'turn_ending': return plural(Number(n.minutes_left) || 2, 'minute') + ' left on ' + the + '.' + (n.next ? ' ' + n.next + ' is next.' : '');
      case 'turn_ended': return 'Your turn is over.' + (sv ? ' ' + plural(sv, 'saved picture') + ' will run first thing next turn.' : '');
      case 'bumped':
        // (the owner gave the card to someone else - Give turn now -: next after them, as the pill says)
        if (n.why === 'given' || n.reason === 'given')
          return 'The owner gave ' + the + ' to someone else, so your turn is paused. You’re next after them'
            + (Number(n.saved_minutes) > 0 ? ', with ' + plural(Math.round(n.saved_minutes), 'minute') + ' still yours.' : '.');
        return 'The owner needed ' + the + ', so your turn is paused. You’re first when it’s back'
          + (Number(n.saved_minutes) > 0 ? ', with ' + Math.round(n.saved_minutes) + ' minutes still yours.' : '.');
      case 'resumed': return 'The card’s back — your turn continues.';
      case 'card_paused': return 'The owner paused sharing for now.';
      case 'card_resumed': return 'The card’s back.';
      case 'removed': return 'The owner took you out of the line.';
      case 'missed': return 'You missed your turn, so you’ve moved back one place.';
      case 'saved_failed': return 'A saved picture couldn’t run again' + (n.reason ? ': ' + n.reason : '.');
      case 'card_problem': return cap(the) + ' isn’t working right now' + (errWhy(c) ? ': ' + errWhy(c).replace(/\.$/, '') : '') + '. Turns on it are paused.';
    }
    return '';
  }
  function banner(n, sticky) {
    if (stopped) return;
    mount();
    var text = noticeText(n);
    if (!text) return;
    var tone = TONE[n.kind] || 'wait';
    var b = el('div', 'banner ' + tone);
    b.setAttribute('role', tone === 'bad' ? 'alert' : 'status');
    if (n.kind) b.setAttribute('data-kind', n.kind);
    // (the host's "stopped sharing for now" notice: its banner goes once a state comes without it - dropBye)
    if (n.closing === true && n.id) { b.setAttribute('data-closing', '1'); b.setAttribute('data-nid', String(n.id)); }
    var early = !!(READY_KINDS[n.kind] && !n.started);
    if (early) b.setAttribute('data-early', '1');   // (old news once the turn starts, or once it's gone)
    if (n.card) b.setAttribute('data-card', n.card);
    var bt = el('div', 'btext');
    if (early) {
      // The host's "Start within 2:00" is when the notice was sent: the banner counts down with the pill
      // instead, or says the card's picture engine is being started (no countdown while it starts).
      var base = text.replace(/\s*\bStart within\b[\s\S]*$/i, '').trim();
      var lv = el('span', 'live');
      lv.setAttribute('data-live', n.kind);
      lv.setAttribute('data-tail', text.slice(base.length).trim());
      if (n.expires_at) lv.setAttribute('data-exp', String(n.expires_at));
      bt.appendChild(document.createTextNode(base));
      bt.appendChild(lv);
      liveOne(lv);
    } else bt.textContent = text;
    b.appendChild(bt);
    var msg = st && st.message ? String(st.message) : '';
    if (n.kind === 'card_paused' && msg) b.appendChild(el('div', 'note', 'Message from the owner: ' + msg));
    var c = card();
    if ((n.kind === 'turn_ended' || n.kind === 'removed') && !(c && myTicket(c)) && !countsAsMe()) {
      var bb = el('div', 'btns');
      bb.appendChild(button('btn pri', 'Get back in line', 'act', 'rejoin'));
      b.appendChild(bb);
    }
    // (Check again always: when this notice reaches the person holding the turn, their card is still
    // "draining", not "error", yet)
    if (n.kind === 'card_problem') {
      var bc = el('div', 'btns');
      bc.appendChild(button('btn', 'Check again', 'act', 'check_again'));
      b.appendChild(bc);
    }
    var x = button('x', '×', 'x');
    x.title = 'Dismiss';
    x.setAttribute('aria-label', 'Dismiss');
    b.appendChild(x);
    banners.insertBefore(b, banners.firstChild);
    while (banners.children.length > 3) banners.removeChild(banners.lastChild);
    if (!(sticky || (STICKY[n.kind] && !n.started))) setTimeout(function () { if (b.parentNode) b.parentNode.removeChild(b); }, 15000);
  }
  function notices(list, firstLoad) {
    if (!Array.isArray(list)) return;
    var changed = false, c = card();
    list.forEach(function (n) {
      if (!n || !n.id || seen.indexOf(n.id) >= 0) return;
      seen.push(n.id); changed = true;
      if (n.card && c && n.card !== c.id) return;
      if (firstLoad && n.at && nowS() - Number(n.at) > 90) return;       // old news when the page opened
      // ("You're 1st in line… opens by itself when it's your turn" next to "Your turn" is old news)
      if ((n.kind === 'joined' || n.kind === 'next_up') && isMine(c)) return;
      // ("It's your turn" for a turn that is already gone - missed, the owner took the card - is old news)
      if (READY_KINDS[n.kind] && c && !isMine(c)) return;
      if (READY_KINDS[n.kind] && started()) {
        // The turn has started already (opening this page can start it): "Start within 2:00 or it goes to
        // the next person" is old news, so only "It's your turn" / "The card's back — your turn
        // continues (9 min)" is shown, and it goes away by itself.
        var tx = n.text ? String(n.text).replace(/\s*\bStart within\b[\s\S]*$/i, '').trim() : '';
        banner({kind: n.kind, card: n.card, text: tx || null, started: true});
      } else banner(n);
      if (READY_KINDS[n.kind]) yourTurn();
    });
    if (changed) { if (seen.length > 200) seen = seen.slice(-200); save('seen', seen); }
  }
  // A "your turn … start within" banner shown before is old news once the turn has started, and once it
  // is no longer this person's turn (missed, the owner took the card back, Gaming): it goes.
  function dropEarly() {
    var c = card();
    if (!banners || !c || !(started() || !isMine(c))) return;
    [].slice.call(banners.querySelectorAll('[data-early="1"]')).forEach(function (b) {
      var cd = b.getAttribute('data-card');
      if (!cd || cd === c.id) b.parentNode.removeChild(b);
    });
  }
  // The live part of a ready banner: the countdown the pill shows, or "Starting …'s picture engine…";
  // the host's own words once it isn't this person's ready turn any more.
  function liveText(kind, tail, exp) {
    var c = card();
    if (c && isMine(c) && !started()) {
      if (starting(c)) return startingText(c);
      var until = readyUntil(c) || Number(exp) || 0;
      if (until) return 'Start within ' + clock(until) + (kind === 'your_turn' ? ' or it goes to the next person.' : '.');
    }
    return tail;
  }
  function liveOne(sp) {
    var s = liveText(sp.getAttribute('data-live'), sp.getAttribute('data-tail') || '', sp.getAttribute('data-exp'));
    s = s ? ' ' + s : '';
    if (sp.textContent !== s) sp.textContent = s;
  }
  function updateLive() {
    if (banners) [].slice.call(banners.querySelectorAll('[data-live]')).forEach(liveOne);
  }
  // The host's "stopped sharing for now… open your app again" banner (its closing notice) is old news as soon as a
  // state from the host comes without that notice: the host is back (a host started again has no notices from
  // before; one still closing down keeps sending it).
  function dropBye(j) {
    if (!banners) return;
    var ids = {};
    ((j && j.notices) || []).forEach(function (n) { if (n && n.id) ids[n.id] = 1; });
    [].slice.call(banners.querySelectorAll('[data-closing="1"]')).forEach(function (b) {
      if (!ids[b.getAttribute('data-nid')] && b.parentNode) b.parentNode.removeChild(b);
    });
  }
  // Once it's this person's turn, banners about waiting ("…your turn is paused", "You're 1st in line…",
  // "You're next…", "The owner paused sharing") are old news.
  function dropWaiting() {
    if (!banners) return;
    var c = card();
    [].slice.call(banners.children).forEach(function (b) {
      var k = b.getAttribute('data-kind'), cd = b.getAttribute('data-card');
      if (k && WAITING_KINDS[k] && (!cd || !c || cd === c.id)) b.parentNode.removeChild(b);
    });
  }
  function ownerMessage() {
    var msg = st && st.message ? String(st.message) : '';
    if (!msg || load('msg') === msg) return;
    save('msg', msg);
    banner({kind: 'message', text: 'Message from the owner: ' + msg});
  }
  // A short two-note chime (WebAudio; the browser may keep it silent until the page has been clicked once).
  function audio() {
    var AC = window.AudioContext || window.webkitAudioContext;
    if (!AC) return null;
    if (!NS.ac) { try { NS.ac = new AC(); } catch (e) { return null; } }
    if (NS.ac.state === 'suspended' && NS.ac.resume) { try { NS.ac.resume(); } catch (e) {} }
    return NS.ac;
  }
  function chime() {
    try {
      var ac = audio();
      if (!ac) return;
      var t0 = ac.currentTime + 0.03;
      [[784, 0], [1175, 0.17]].forEach(function (p) {
        var o = ac.createOscillator(), g = ac.createGain();
        o.type = 'sine';
        o.frequency.value = p[0];
        g.gain.setValueAtTime(0.0001, t0 + p[1]);
        g.gain.exponentialRampToValueAtTime(0.2, t0 + p[1] + 0.02);
        g.gain.exponentialRampToValueAtTime(0.0001, t0 + p[1] + 0.55);
        o.connect(g); g.connect(ac.destination);
        o.start(t0 + p[1]); o.stop(t0 + p[1] + 0.6);
      });
      NS.chimes = (NS.chimes || 0) + 1;
    } catch (e) {}
  }
  function yourTurn() {
    if (Date.now() - chimedAt < 20000) return;
    chimedAt = Date.now();
    chime();
    if (document.hidden && !titleMark) {
      titleMark = '● Your turn — ';
      document.title = titleMark + document.title;
    }
  }
  function unmarkTitle() {
    if (titleMark && document.title.indexOf(titleMark) === 0) document.title = document.title.slice(titleMark.length);
    titleMark = '';
  }
  // (Unlocks the chime on the first click or key on the page; never stops or changes the event.)
  function unlock() {
    audio();
    document.removeEventListener('pointerdown', unlock, true);
    document.removeEventListener('keydown', unlock, true);
  }
  document.addEventListener('pointerdown', unlock, {capture: true, passive: true});
  document.addEventListener('keydown', unlock, {capture: true, passive: true});

  // ------------------------------------------------------------------ buttons
  var CONFIRM = {done: 'End my turn?', leave: 'Leave the line?'};
  var DONE = {leave: 'You’ve left the line.', done: 'Your turn is over. Thanks!', rejoin: 'You’re in line.'};
  // A button that asks first: ARMED {a, until} says which action is asking, so a redraw meanwhile draws
  // the new button still asking, and its second click (within 4 s) acts.
  function isArmed(a) { return !!(ARMED && ARMED.a === a && Date.now() < ARMED.until); }
  function armLook(b, a) {
    if (b.getAttribute('data-armed') === '1') return;
    b.setAttribute('data-label', b.textContent);
    b.setAttribute('data-armed', '1');
    b.textContent = CONFIRM[a];
    b.classList.add(P + 'armed');
  }
  function arm(b, a) {
    ARMED = {a: a, until: Date.now() + 4000};
    armLook(b, a);
    setTimeout(function () {
      if (isArmed(a)) return;
      if (ARMED && ARMED.a === a) ARMED = null;
      if (!shadow) return;
      [].slice.call(shadow.querySelectorAll('[data-armed="1"]')).forEach(function (x) {
        if (x.getAttribute('data-a') !== a) return;
        x.removeAttribute('data-armed'); x.textContent = x.getAttribute('data-label'); x.classList.remove(P + 'armed');
      });
    }, 4050);
  }
  function act(a, b) {
    if (CONFIRM[a] && !isArmed(a)) return arm(b, a);
    if (CONFIRM[a]) ARMED = null;
    b.disabled = true;
    fetch('/__aihost/act', {method: 'POST', credentials: 'same-origin', cache: 'no-store',
                            headers: {'Content-Type': 'application/json', 'X-AIHost': '1'},
                            body: JSON.stringify({action: a})})
      .then(function (r) {
        return r.json().catch(function () { return {ok: false, error: 'The host answered with error ' + r.status + '.'}; });
      })
      .then(function (j) {
        if (!j || !j.ok) return banner({kind: 'error', text: (j && j.error) || 'That didn’t work.'});
        if (a === 'leave') { var lc = card(); leftMem = {card: (lc && lc.id) || '', at: nowS() * 1000}; save('left', leftMem); }
        if (a === 'rejoin') { leftMem = null; save('left', null); }
        var t = DONE[a];
        if (a === 'let_next_go') t = j.position ? 'Done. You’re ' + ord(j.position) + ' in line now.' : 'Done. The next person goes first.';
        if (a === 'check_again') t = j.state && j.state !== 'error' ? 'It’s working again.' : 'Still not working.';
        if (t) banner({kind: 'ok', text: t});
        open = false;
        wake();
      })
      .catch(function () { banner({kind: 'error', text: 'Couldn’t reach the host.'}); })
      .then(function () { b.disabled = false; });
  }
  function onClick(e) {
    var b = e.target && e.target.closest ? e.target.closest('[data-ov]') : null;
    if (!b) return;
    var k = b.getAttribute('data-ov');
    if (k === 'act') return act(b.getAttribute('data-a'), b);
    if (k === 'panel') { open = !open; return render(); }
    if (k === 'min') { compact = true; open = false; save('compact', true); return render(); }
    if (k === 'expand') { compact = false; save('compact', false); return render(); }
    if (k === 'x') { var bn = b.parentNode; if (bn && bn.parentNode) bn.parentNode.removeChild(bn); }
  }

  // ------------------------------------------------------------------ listening to the host
  function sleepy() {
    if (!document.hidden || !hiddenAt) return false;
    var d = Date.now() - hiddenAt;
    return d > HIDDEN_MAX || (d > HIDDEN_IDLE && !atStake());
  }
  function schedule(ms) {
    clearTimeout(timer); timer = 0;
    if (stopped) return;
    if (sleepy()) { running = false; return; }
    running = true;
    timer = setTimeout(poll, ms);
  }
  function quit() {
    stopped = true; running = false;
    clearTimeout(timer); stopTick();
    clearTimeout(laterTimer); later = null;
    if (root && root.parentNode) root.parentNode.removeChild(root);
  }
  function apply(j) {
    if (!j || typeof j !== 'object') return;
    var firstLoad = !st;
    st = j;
    rev = Number(j.rev) || rev;
    if (typeof j.now === 'number') skew = j.now - Date.now() / 1000;
    notices(j.notices, firstLoad);
    dropBye(j);
    dropEarly();
    var c = card(), mine = isMine(c);
    if (mine && mineWas !== true) dropWaiting();
    if (mineWas === false && mine) yourTurn();
    mineWas = mine;
    // (back in line or holding the turn: this tab's own Leave is over)
    if (leftMem && c && (myTicket(c) || (c.holder && c.holder.you))) { leftMem = null; save('left', null); }
    render();
    ownerMessage();
  }
  // A new state while a mouse button is down on the overlay waits for the click (at most 8 s); the
  // newest one is then drawn. (Each state carries the last hour's notices, so none is lost by waiting.)
  function holding() { return !!down && Date.now() - down < 8000; }
  function take(j) {
    if (j && typeof j === 'object') {
      rev = Number(j.rev) || rev;
      if (typeof j.now === 'number') skew = j.now - Date.now() / 1000;
    }
    if (!holding()) return apply(j);
    later = j;
    if (!laterTimer) laterTimer = setTimeout(function () { laterTimer = 0; down = 0; flush(); }, 8100);
  }
  function flush() {
    if (!later) return;
    var j = later;
    later = null;
    clearTimeout(laterTimer); laterTimer = 0;
    apply(j);
  }
  function release() {
    if (!down) return;
    setTimeout(function () { down = 0; flush(); }, 0);       // (after the click event of this press)
  }
  window.addEventListener('pointerup', release, true);
  window.addEventListener('pointercancel', release, true);
  window.addEventListener('blur', release);
  function poll() {
    timer = 0;
    if (stopped || inflight) return;
    if (sleepy()) { running = false; return; }
    running = true; inflight = true;
    var c = window.AbortController ? new AbortController() : null, late = false;
    ctl = c;
    var guard = setTimeout(function () { late = true; if (c) c.abort(); }, POLL_GUARD);
    var url = '/__aihost/state?since=' + encodeURIComponent(first ? 0 : rev) + '&wait=' + (first ? 0 : 25);
    var was = rev, lp = !first, t0 = Date.now();
    fetch(url, {cache: 'no-store', credentials: 'same-origin', signal: c ? c.signal : undefined})
      .then(function (r) {
        if (r.status === 401 || r.status === 403 || r.status === 404) { var g = new Error('gone'); g.gone = r.status; throw g; }
        if (!r.ok) throw new Error('status ' + r.status);
        return r.json();
      })
      .then(function (j) {
        clearTimeout(guard); inflight = false; ctl = null;
        fails = 0; lostSince = 0; first = false;
        // (a long-poll answered at once with nothing new - the host closing down, or an older one - is
        // asked again in 2, 5, then 15 s, not in a loop)
        var same = lp && (Number(j && j.rev) || rev) === was && Date.now() - t0 < 1000;
        quick = same ? quick + 1 : 0;
        take(j);
        schedule(same ? QUICK[Math.min(quick, QUICK.length) - 1] : 0);
      }, function (e) {
        clearTimeout(guard); inflight = false; ctl = null;
        if (e && e.gone) return quit();
        if (c && c.signal.aborted && !late) { running = false; return; }   // stopped on purpose
        fails++;
        if (!lostSince) lostSince = Date.now();
        if (st && !holding()) render();
        schedule(BACKOFF[Math.min(fails - 1, BACKOFF.length - 1)]);
      });
  }
  function wake() {
    if (stopped || inflight) return;
    clearTimeout(timer); timer = 0;
    poll();
  }
  document.addEventListener('visibilitychange', function () {
    if (stopped) return;
    if (document.hidden) { hiddenAt = Date.now(); stopTick(); return; }
    hiddenAt = 0;
    unmarkTitle();
    if (st) render();
    if (!running) wake();
  });

  NS.wake = wake;
  NS.stop = quit;
  NS.state = function () { return st; };
  NS.chimes = 0;
  if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', function () { poll(); });
  else poll();
})();
