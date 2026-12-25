/* bubble.js: the small window next to an element. Either "what should I do with this?" after pointing,
 * or "do this?" before the model acts. It only works with the key the panel gave it: a site that puts
 * this page in a frame itself gets an empty box. */
const $ = (id) => document.getElementById(id);
const key = location.hash.slice(1);
const born = Date.now();
const tell = (kind, more = {}) => chrome.runtime.sendMessage({ to: 'panel', kind, key, ...more });

function size() { tell('bubble-size', { height: Math.ceil($('box').getBoundingClientRect().height) + 2 }).catch(() => {}); }
function button(text, cls, act) {
  const b = document.createElement('button');
  b.type = 'button'; b.textContent = text; if (cls) b.className = cls;
  // A click already on its way when this window appeared doesn't count.
  b.addEventListener('click', (e) => { if (e.isTrusted && Date.now() - born > 350) act(); });
  return b;
}
function draw(m) {
  for (const [k, v] of Object.entries(m.theme || {})) document.documentElement.style.setProperty('--' + k, v);
  $('box').hidden = false;
  const doing = m.mode === 'pick';
  $('form').hidden = $('quick').hidden = !doing;
  $('ask').hidden = $('choices').hidden = doing;
  $('what').replaceChildren();
  if (doing) {
    const b = document.createElement('b'); b.textContent = m.word;
    $('what').append(b, m.label ? ` ${m.label}` : '');
    quick(m.quick || []);
    $('say').focus();
  } else {
    $('what').textContent = 'AI Suite wants to';
    $('ask').textContent = m.text;
    $('choices').replaceChildren(button('Do it', 'main', () => tell('answer', { answer: 'yes' })), button('Skip', '', () => tell('answer', { answer: 'no' })));
    if (m.site) $('choices').append(button(`Allow all on ${m.site}`, '', () => tell('answer', { answer: 'site' })));
  }
  size();
}
function quick(list) {
  $('quick').replaceChildren(...list.map((q) => button(q.text, q.own ? 'own' : '', () => tell('do', { text: q.text }))));
  size();
}
$('form').addEventListener('submit', (e) => { e.preventDefault(); const t = $('say').value.trim(); if (t) tell('do', { text: t }); });
$('close').addEventListener('click', () => tell('bubble-close'));
document.addEventListener('keydown', (e) => { if (e.key === 'Escape') tell('bubble-close'); });
chrome.runtime.onMessage.addListener((m) => { if (m.to === 'bubble' && m.key === key && m.quick) quick(m.quick); });
if (key) tell('bubble-ready').then((m) => { if (m && m.mode) draw(m); }).catch(() => {});
