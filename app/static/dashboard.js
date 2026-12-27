const $ = id => document.getElementById(id);
const el = (tag, text, cls) => { const e = document.createElement(tag); if (text != null) e.textContent = text; if (cls) e.className = cls; return e; };
const words = s => s.replaceAll('_', ' ').replace(/^./, c => c.toUpperCase());
let key = sessionStorage.getItem('kudiguard') || '';
const get = async path => {
  const r = await fetch(path, { headers: { Authorization: `Bearer ${key}` } });
  if (r.status === 401) throw new Error('That API key is not right. Check it and try again.');
  if (!r.ok) throw new Error((await r.json().catch(() => ({}))).detail || `The server answered ${r.status}. Try again.`);
  return r.json();
};
async function open(reference) {
  const o = await get('/v1/orders/' + encodeURIComponent(reference)), list = el('ol');
  for (const h of o.history) { const li = el('li'); li.append(el('strong', words(h.kind)), el('div', h.detail), el('small', new Date(h.at).toLocaleString())); list.append(li); }
  $('detail').replaceChildren(el('h2', o.reference), list);
}
async function load() {
  const [orders, problems, chain] = await Promise.all(['/v1/orders', '/v1/problems', '/v1/history/check'].map(get));
  $('orders').replaceChildren(...orders.map(o => {
    const tr = el('tr'), td = el('td'), b = el('button', o.reference); b.onclick = () => open(o.reference); td.append(b);
    tr.append(td, el('td', `${o.amount} ${o.currency}`), el('td', words(o.state)), el('td', o.deliver ? 'Yes' : 'No, hold', o.deliver ? 'yes' : 'no')); return tr;
  }));
  $('none').hidden = orders.length > 0;
  const items = [...problems.rejected.map(r => [`${r.count} rejected from ${r.provider}`, words(r.reason)]), ...problems.payments.map(p => [words(p.kind), p.detail])];
  $('problems').replaceChildren(...(items.length ? items : [['All clear', 'Nothing needs your attention.']]).map(([a, b]) => { const li = el('li'); li.append(el('strong', a), el('div', b)); return li; }));
  $('chain').textContent = chain.intact ? 'History intact' : `History was changed at line ${chain.broken_at}`;
  $('login').hidden = true; $('app').hidden = $('tools').hidden = false;
}
const fail = e => { sessionStorage.removeItem('kudiguard'); $('bad').textContent = e.message; $('login').hidden = false; $('app').hidden = $('tools').hidden = true; };
$('login').onsubmit = e => { e.preventDefault(); $('bad').textContent = ''; key = $('key').value.trim(); load().then(() => sessionStorage.setItem('kudiguard', key)).catch(fail); };
$('refresh').onclick = () => load().catch(fail);
$('out').onclick = () => { sessionStorage.removeItem('kudiguard'); location.reload(); };
if (key) load().catch(fail);
