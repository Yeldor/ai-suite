/* rules.js: what needs the person's yes. Plain functions, no browser access (tested on their own).
 *
 * The model never decides this: the panel works it out from what the control really is (its role, its
 * words, its form), so nothing a page or a model says can talk its way past it.
 */

export const siteOf = (url) => {
  try {
    const u = new URL(url);
    return /^https?:$/.test(u.protocol) ? u.host.replace(/^www\./, '') : '';
  } catch { return ''; }
};

// Pages no extension may touch, or that shouldn't be driven.
export function offLimits(url) {
  if (!url) return 'an empty tab';
  let u;
  try { u = new URL(url); } catch { return 'this page'; }
  if (/^(chrome|edge|brave|opera|vivaldi|about|devtools|chrome-extension|extension|moz-extension|view-source):$/.test(u.protocol)) return "the browser's own page";
  if (u.host === 'chromewebstore.google.com' || (u.host === 'chrome.google.com' && u.pathname.startsWith('/webstore')) || u.host === 'microsoftedge.microsoft.com') return 'the extension store';
  if (u.protocol === 'file:') return 'a file on this computer';
  if (!/^https?:$/.test(u.protocol)) return 'this kind of page';
  return '';
}

// The words on a button that mean something leaves, costs or is lost. English first, then the
// languages this is likely to meet (Spanish, French, German, Portuguese, Italian, Arabic).
const W = (list) => new RegExp(`(^|[^\\p{L}])(${list.join('|')})(?![\\p{L}])`, 'iu');
const MONEY = W(['buy( it)?( now)?', 'purchase', 'pay( now)?', 'place (your |the |my )?(order|bid)', 'order now', 'complete (your |the )?(order|purchase|booking)', 'check ?out', 'donate',
  'subscribe', 'start (your |my )?(free )?trial', 'upgrade( now| plan)?', 'transfer( money)?', 'send money', 'withdraw', 'deposit', 'bid( now)?', 'add funds', 'top ?up', 'book( now)?', 'reserve( now)?',
  'comprar', 'pagar', 'acheter', 'payer', 'commander', 'kaufen', 'bezahlen', 'zahlungspflichtig.*', 'bestellen', 'acquista', 'paga', 'اشتر', 'شراء', 'اشتري', 'ادفع', 'الدفع', 'دفع', 'اطلب الآن', 'تبرع']);
const SEND = W(['send', 'post', 'publish', 'reply', 'reply all', 'comment', 'tweet', 'repost', 'retweet', 'share( now)?', 'submit', 'apply( now)?', 'forward', 'invite', 'go live', 'upload',
  'register', 'sign up', 'create (an )?account', 'join( now)?', 'enviar', 'publicar', 'envoyer', 'publier', 'senden', 'absenden', 'veröffentlichen', 'invia', 'pubblica', 'إرسال', 'ارسال', 'أرسل', 'نشر', 'انشر', 'مشاركة', 'تقديم']);
const LOSE = W(['delete( .*)?', 'remove( .*)?', 'erase( .*)?', 'discard( .*)?', 'empty (trash|bin|cart)', 'clear all', 'reset( .*)?', 'cancel (my |your |the )?(subscription|membership|order|plan|booking|account)',
  'unsubscribe', 'deactivate( .*)?', 'close (my |your )?account', 'log ?out( .*)?', 'sign ?out( .*)?', 'unfriend', 'unfollow', 'block( .*)?', 'archive( .*)?', 'revoke( .*)?',
  'eliminar', 'borrar', 'supprimer', 'löschen', 'elimina', 'apagar', 'excluir', 'حذف', 'احذف', 'إزالة', 'تسجيل الخروج']);
const AGREE = W(['i agree', 'agree( .*)?', 'accept( .*)?', 'i accept', 'allow( .*)?', 'authori[sz]e( .*)?', 'grant( .*)?', 'confirm( .*)?', 'install( .*)?', 'add to (chrome|edge)', 'download( .*)?', 'save changes',
  'aceptar', 'accepter', 'akzeptieren', 'zustimmen', 'accetta', 'aceitar', 'موافق', 'أوافق', 'قبول', 'تأكيد']);

const CONSENT = /(^|[^\p{L}])(agree|accept|consent|authori[sz]e|acknowledge|aceptar?|acepto|accepte|akzeptiere|stimme .*zu|accetto|aceito|أوافق|اوافق|موافق|أقبل)(?![\p{L}])/iu;
const short = (s) => (s && s.length <= 60 ? s : '');

/* Why this one always needs a yes, or '' when it's ordinary.
 * kind: click | type | choose | key | go; facts: page.js facts(); more: {enter, key, address, from, asked} */
export function riskOf(kind, facts, more = {}) {
  const f = facts || {};
  if (kind === 'go') {
    // A new site with a long query could carry what was read on this one somewhere else.
    let u;
    try { u = new URL(more.address); } catch { return ''; }
    const site = siteOf(more.address), same = site === siteOf(more.from || '');
    const named = (more.asked || '').toLowerCase().includes(site.replace(/^.*?([^.]+\.[^.]+)$/, '$1'));
    const search = /(^|\.)(google|bing|duckduckgo|ecosia|startpage|brave|yahoo|wikipedia|youtube)\.[a-z.]+$/.test(site);
    if (!same && !named && !search && (u.search.length + u.hash.length > 40 || u.pathname.length > 160)) return 'carries';
    return '';
  }
  const enters = kind === 'key' ? more.key === 'Enter' : kind === 'type' && more.enter;
  if (kind === 'type' && !enters) return '';
  if (kind === 'choose') return '';
  if (kind === 'key' && !enters) return ['Delete', 'Backspace'].includes(more.key) && !f.editable ? 'lose' : '';
  if (enters) {
    if (f.form && f.form.search) return '';
    if (f.form && (f.form.method === 'post' || f.form.personal || f.form.secret)) return 'send';
    if (f.editable && (f.multiline || !f.form) && !/search|filter|find|بحث/i.test(f.name || '')) return 'send';
    if (!f.editable) return riskOf('click', f);
    return '';
  }
  // click
  const words = short(f.name);
  if (f.role === 'link' && f.href && siteOf(f.href) && !f.download && !MONEY.test(words) && !LOSE.test(words)) {
    // A plain link only opens a page ("Reply policy", "Comments").
    return '';
  }
  if (MONEY.test(words)) return 'money';
  if (LOSE.test(words)) return 'lose';
  if (f.form && f.form.search && f.submits) return '';
  if (SEND.test(words)) return 'send';
  // Consent boxes come with long sentences ("I have read and agree to the ..."): the words count at any length.
  if (['checkbox', 'switch', 'radio'].includes(f.role) && CONSENT.test(f.name || '')) return 'agree';
  if (AGREE.test(words) || f.download) return 'agree';
  if (f.submits && f.form && (f.form.method === 'post' || f.form.personal || f.form.secret)) return 'send';
  return '';
}

export const RISK_WORDS = {
  money: 'This can spend money or place an order.',
  send: 'This sends or submits something.',
  lose: 'This removes something or signs you out.',
  agree: 'This agrees to, confirms or downloads something.',
  carries: 'This opens a new site with a long address, which could carry information to it.',
};

/* A web address, or null when it's words to search for. */
export function toAddress(text) {
  const t = String(text || '').trim();
  if (!t) return null;
  if (/^https?:\/\//i.test(t)) { try { return new URL(t).href; } catch { return null; } }
  if (/^[a-z][a-z0-9+.-]*:/i.test(t) && !/^[^/:]+:\d+(\/|$)/.test(t)) return null;      // javascript:, file:, data: ...
  if (/\s/.test(t)) return null;
  if (/^(localhost|\d{1,3}(\.\d{1,3}){3})(:\d+)?(\/|$)/i.test(t)) return 'http://' + t;
  if (/^[\p{L}\d-]+(\.[\p{L}\d-]+)*\.[\p{L}]{2,}(:\d+)?([/?#].*)?$/iu.test(t)) { try { return new URL('https://' + t).href; } catch { return null; } }
  return null;
}
export const badScheme = (text) => /^\s*(javascript|data|file|chrome|edge|about|blob|view-source|vbscript|chrome-extension)\s*:/i.test(String(text || ''));
