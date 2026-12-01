// Ręczny papier (tylko symulacja, bez prawdziwych transakcji).
// Kandydaci = ostatnie launche z forensics_summary.json; cena na żywo z konta krzywej pump.fun (getMultipleAccounts),
// wejście/wyjście symulowane po krzywej (x*y=k) z kosztem na stronę. Pozycje zapisywane tylko w tej przeglądarce (localStorage).
(() => {
const $ = id => document.getElementById(id);
const esc = s => String(s ?? '').replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
const coin = (mint, label) => `<a href="https://pump.fun/coin/${encodeURIComponent(mint)}" target="_blank" rel="noopener noreferrer">${esc(label || mint.slice(0,8)+'…')}</a>`;
const pct = v => v == null || !isFinite(v) ? '–' : `<span class="${v > 0 ? 'pos' : 'neg'}">${v > 0 ? '+' : ''}${(v*100).toFixed(1)}%</span>`;
const secs = s => s < 90 ? `${Math.round(s)} s` : `${(s/60).toFixed(1)} min`;
const usd = v => v == null ? '–' : '$' + (v >= 1000 ? (v/1000).toFixed(1) + 'k' : Math.round(v));

const INIT_REAL_TOK = 793.1e12;           // rzeczywiste tokeny na krzywej na starcie (jednostki surowe, 6 miejsc)
const KEY = 'pf_paper_v1';
const cfg = { rpc: 'https://solana-rpc.publicnode.com', stake: 0.07, cost: 0.03, minProg: 5, hideRed: true };
let state = { open: [], closed: [] };
try { const s = JSON.parse(localStorage.getItem(KEY) || 'null'); if (s) { state = s.state || state; Object.assign(cfg, s.cfg || {}); } } catch {}
const save = () => { try { localStorage.setItem(KEY, JSON.stringify({ state, cfg })); } catch {} };

let launches = [], solUsd = null;
const live = new Map();   // curve -> {vTok, vSol, rTok, rSol, complete, hist:[[ts, spot, rSol]], peak}

// ---------- matematyka krzywej
const spot = c => (c.vSol / 1e9) / (c.vTok / 1e6);                          // SOL za 1 token
const progress = c => Math.max(0, Math.min(1, (INIT_REAL_TOK - c.rTok) / INIT_REAL_TOK));
const buyTokens = (c, sol) => { const inp = sol * 1e9 * (1 - cfg.cost); return c.vTok - (c.vTok * c.vSol) / (c.vSol + inp); };  // surowe
const sellSol = (c, tok) => ((c.vSol - (c.vTok * c.vSol) / (c.vTok + tok)) / 1e9) * (1 - cfg.cost);

async function rpc(method, params) {
  const r = await fetch(cfg.rpc, { method: 'POST', headers: { 'content-type': 'application/json' }, body: JSON.stringify({ jsonrpc: '2.0', id: 1, method, params }) });
  const j = await r.json(); if (j.error) throw new Error(j.error.message); return j.result;
}
function parseCurve(acc) {
  if (!acc) return null;
  const b = Uint8Array.from(atob(acc.data[0]), ch => ch.charCodeAt(0));
  if (b.length < 49) return null;
  const dv = new DataView(b.buffer), u = o => Number(dv.getBigUint64(o, true));
  return { vTok: u(8), vSol: u(16), rTok: u(24), rSol: u(32), complete: b[48] === 1 };
}
async function pollCurves(curves) {
  const now = Date.now();
  for (let i = 0; i < curves.length; i += 100) {
    const chunk = curves.slice(i, i + 100);
    let res; try { res = await rpc('getMultipleAccounts', [chunk, { encoding: 'base64' }]); } catch { continue; }
    res.value.forEach((acc, k) => {
      const c = parseCurve(acc); if (!c) return;
      const prev = live.get(chunk[k]) || { hist: [], peak: 0 };
      const p = spot(c);
      prev.hist.push([now, p, c.rSol]); while (prev.hist.length && now - prev.hist[0][0] > 120000) prev.hist.shift();
      live.set(chunk[k], Object.assign(prev, c, { peak: Math.max(prev.peak, p), ts: now }));
    });
  }
}
async function pollSolUsd() {
  try { const j = await (await fetch('https://api.geckoterminal.com/api/v2/simple/networks/solana/token_price/So11111111111111111111111111111111111111112')).json();
    solUsd = +Object.values(j.data.attributes.token_prices)[0]; } catch {}
}
// cena po graduacji (PumpSwap) - z GeckoTerminal, w SOL za token
async function gradSpot(mint) {
  if (!solUsd) return null;
  try { const j = await (await fetch(`https://api.geckoterminal.com/api/v2/simple/networks/solana/token_price/${mint}`)).json();
    const v = +Object.values(j.data.attributes.token_prices)[0]; return v ? v / solUsd : null; } catch { return null; }
}

// ---------- światła
function features(L) {
  const c = live.get(L.curve); if (!c) return null;
  const now = Date.now(), p = spot(c);
  const old = c.hist.find(h => now - h[0] <= 30000) || c.hist[0];
  return { p, prog: progress(c), drop: c.peak ? 1 - p / c.peak : 0, ch30: old ? p / old[1] - 1 : 0,
           inflow30: old ? (c.rSol - old[2]) / 1e9 : 0, age: now / 1000 - L.ts, complete: c.complete,
           mcUsd: solUsd ? p * 1e9 * solUsd : null };
}
function signal(L, F, serial) {
  const red = [], yel = [], f = L.funding || {};
  if (L.score >= 6) red.push(`wynik forensics ${L.score} (ustawiony launch)`);
  if (L.dispersal_recipients_n >= 3) red.push(`portfele z bundla rozesłały tokeny na ${L.dispersal_recipients_n} nowych adresów (ukrywanie)`);
  if (f.funded_by_creator >= 2) red.push(`${f.funded_by_creator} portfele kupujące na starcie zasilił sam twórca`);
  if (f.shared_funder_n >= 2) red.push(`wspólne źródło pieniędzy dla ${f.shared_funder_n} kupujących na starcie`);
  if (L.bundle_pct >= 30) red.push(`${L.bundle_pct}% monet wykupione w chwili powstania`);
  if (F && F.drop >= 0.4) red.push(`cena ${Math.round(F.drop*100)}% poniżej szczytu — możliwy zrzut`);
  if (L.bundle_pct >= 10 && L.bundle_pct < 30) yel.push(`${L.bundle_pct}% monet wykupione w chwili powstania`);
  if (L.score >= 3 && L.score < 6) yel.push(`wynik forensics ${L.score}`);
  if (f.fresh_n >= 3) yel.push(`${f.fresh_n} świeżych portfeli kupujących na starcie`);
  if (f.creator_funder_hub && f.creator_age_h != null && f.creator_age_h < 2) yel.push(`twórca: portfel sprzed ${f.creator_age_h} h zasilony z giełdy`);
  if (L.dev_pct >= 10) yel.push(`twórca kupił ${L.dev_pct}%`);
  if (serial >= 3) yel.push(`seryjny twórca: ${serial} coinów w ostatnich minutach`);
  if (F) {
    if (F.age < 60) yel.push('za wcześnie — mniej niż 60 s, mało danych');
    if (F.prog >= 0.85) yel.push(`krzywa w ${Math.round(F.prog*100)}% — blisko graduacji (w naszych danych wejście przy 90–95% średnio −18…−22%)`);
    if (F.drop >= 0.2 && F.drop < 0.4) yel.push(`cena ${Math.round(F.drop*100)}% poniżej szczytu`);
    if (F.age > 120 && F.inflow30 <= 0) yel.push('brak nowych zakupów w ostatnich 30 s');
  }
  const lvl = red.length ? 'red' : yel.length ? 'yel' : 'grn';
  return { lvl, why: red.length ? red : yel.length ? yel : ['nie znaleziono znanych pułapek (to nie znaczy, że będzie zysk)'] };
}
const dot = s => `<span class="sig sig-${s.lvl}" title="${esc(s.why.join('\n'))}">${s.lvl === 'red' ? 'UNIKAJ' : s.lvl === 'yel' ? 'UWAGA' : 'OK'}</span>`;

// ---------- pozycje
function enter(mint) {
  const L = launches.find(x => x.mint === mint), c = L && live.get(L.curve);
  if (!c || c.complete) return alert('Brak aktualnej ceny z krzywej — spróbuj za chwilę.');
  const F = features(L), S = signal(L, F, serialCount(L.creator));
  const tok = buyTokens(c, cfg.stake);
  state.open.push({ id: Date.now(), mint, curve: L.curve, symbol: L.symbol, entryTs: Date.now(), stake: cfg.stake, cost: cfg.cost,
                    tokens: tok, entrySpot: spot(c), entryAvg: cfg.stake / (tok / 1e6), sig: S.lvl, sigWhy: S.why, bestRes: null });
  save(); render();
}
function valueNow(pos) {
  const c = live.get(pos.curve); if (!c) return null;
  if (c.complete) return pos.gradSpot ? (pos.tokens / 1e6) * pos.gradSpot * (1 - pos.cost) : null;
  return sellSol(c, pos.tokens);
}
function exit(id) {
  const i = state.open.findIndex(p => p.id === id); if (i < 0) return;
  const pos = state.open[i], v = valueNow(pos);
  if (v == null) return alert('Brak aktualnej ceny — spróbuj za chwilę.');
  state.open.splice(i, 1);
  state.closed.unshift({ ...pos, exitTs: Date.now(), result: v / pos.stake - 1 });
  save(); render();
}
const serialCount = creator => launches.filter(x => x.creator === creator).length;

// ---------- widok
function kpis(id, items) { $(id).innerHTML = items.map(([k, v]) => `<div class="kpi"><div class="k">${k}</div><div class="v">${v}</div></div>`).join(''); }
function table(id, head, rows) {
  $(id).innerHTML = `<thead><tr>${head.map(h => `<th>${h}</th>`).join('')}</tr></thead><tbody>${rows.length ? rows.map(r => `<tr>${r.map((c, i) => `<td${head[i] === 'dlaczego' ? ' class="why"' : ''}>${c}</td>`).join('')}</tr>`).join('') : `<tr><td class="mut" colspan="${head.length}">brak</td></tr>`}</tbody>`;
}
function render() {
  const rows = [];
  for (const L of launches) {
    const F = features(L); if (!F || F.complete || F.prog * 100 < cfg.minProg) continue;
    const S = signal(L, F, serialCount(L.creator)); if (cfg.hideRed && S.lvl === 'red') continue;
    rows.push({ L, F, S });
  }
  rows.sort((a, b) => b.F.inflow30 - a.F.inflow30);
  table('pp-cand', ['sygnał', 'coin', 'wiek', 'postęp krzywej', 'MC', 'zmiana 30 s', 'napływ 30 s', 'od szczytu', 'dlaczego', ''],
    rows.slice(0, 40).map(({ L, F, S }) => [dot(S), coin(L.mint), secs(F.age), `${(F.prog*100).toFixed(0)}%`, usd(F.mcUsd), pct(F.ch30),
      `${F.inflow30 >= 0 ? '+' : ''}${F.inflow30.toFixed(2)} SOL`, F.drop > 0.005 ? pct(-F.drop) : '–', esc(S.why.join('; ')),
      `<button class="btn" data-enter="${esc(L.mint)}">Wchodzę (papier)</button>`]));
  $('pp-cand-n').textContent = `${rows.length} pasuje do filtra, pokazane do 40, sortowanie: największy napływ SOL w 30 s`;
  table('pp-open', ['coin', 'sygnał przy wejściu', 'w pozycji', 'stawka', 'wynik teraz', 'najlepszy', ''],
    state.open.map(p => { const v = valueNow(p), r = v == null ? null : v / p.stake - 1; if (r != null) p.bestRes = Math.max(p.bestRes ?? r, r);
      return [coin(p.mint), `<span class="sig sig-${p.sig}" title="${esc((p.sigWhy || []).join('\n'))}">${p.sig === 'red' ? 'UNIKAJ' : p.sig === 'yel' ? 'UWAGA' : 'OK'}</span>`,
        secs((Date.now() - p.entryTs) / 1000), `${p.stake} SOL`, live.get(p.curve)?.complete && !p.gradSpot ? '<span class="warn">graduacja — czekam na cenę</span>' : pct(r), pct(p.bestRes),
        `<button class="btn" data-exit="${p.id}">Wychodzę</button>`]; }));
  const R = state.closed.map(p => p.result);
  const by = lvl => { const a = state.closed.filter(p => p.sig === lvl).map(p => p.result); return a.length ? `${a.length} • ${pct(a.reduce((s, x) => s + x, 0) / a.length)}` : '–'; };
  const med = a => { const s = [...a].sort((x, y) => x - y); return s.length ? s[Math.floor(s.length / 2)] : null; };
  kpis('pp-kpis', [['zamknięte', R.length], ['trafność', R.length ? Math.round(100 * R.filter(x => x > 0).length / R.length) + '%' : '–'],
    ['średni wynik', R.length ? pct(R.reduce((s, x) => s + x, 0) / R.length) : '–'], ['mediana', pct(med(R))],
    ['suma (SOL)', R.length ? state.closed.reduce((s, p) => s + p.result * p.stake, 0).toFixed(3) : '–'],
    ['wejścia na OK', by('grn')], ['na UWAGA', by('yel')], ['na UNIKAJ', by('red')]]);
  table('pp-closed', ['coin', 'sygnał', 'czas w pozycji', 'wynik', 'najlepszy w trakcie'],
    state.closed.slice(0, 100).map(p => [coin(p.mint), `<span class="sig sig-${p.sig}">${p.sig === 'red' ? 'UNIKAJ' : p.sig === 'yel' ? 'UWAGA' : 'OK'}</span>`,
      secs((p.exitTs - p.entryTs) / 1000), pct(p.result), pct(p.bestRes)]));
  $('pp-status').textContent = `ceny z ${cfg.rpc} • SOL = ${solUsd ? '$' + solUsd.toFixed(2) : '?'} • kandydatów śledzonych: ${launches.length} • ${new Date().toLocaleTimeString('pl-PL')}`;
}

// ---------- pętle
async function loadLaunches() {
  try { const s = await (await fetch('live/forensics_summary.json?t=' + Date.now(), { cache: 'no-store' })).json();
    const cut = Date.now() / 1000 - 20 * 60; launches = (s.launches || []).filter(L => L.curve && L.ts > cut); } catch {}
}
let busy = false;
async function tickCandidates() { if (busy) return; busy = true; try { await pollCurves([...new Set(launches.map(L => L.curve))]); render(); } finally { busy = false; } }
async function tickOpen() {
  if (!state.open.length) return;
  await pollCurves([...new Set(state.open.map(p => p.curve))]);
  for (const p of state.open) if (live.get(p.curve)?.complete) { const g = await gradSpot(p.mint); if (g) p.gradSpot = g; }
  render();
}

// ---------- ustawienia i zdarzenia
function bindSettings() {
  $('pp-stake').value = cfg.stake; $('pp-cost').value = cfg.cost * 100; $('pp-minprog').value = cfg.minProg; $('pp-hidered').checked = cfg.hideRed;
  $('pp-stake').onchange = e => { cfg.stake = Math.max(0.001, +e.target.value || 0.07); save(); };
  $('pp-cost').onchange = e => { cfg.cost = Math.max(0, (+e.target.value || 0) / 100); save(); };
  $('pp-minprog').onchange = e => { cfg.minProg = +e.target.value || 0; save(); render(); };
  $('pp-hidered').onchange = e => { cfg.hideRed = e.target.checked; save(); render(); };
  $('pp-reset').onclick = () => { if (confirm('Usunąć całą historię papierowych transakcji z tej przeglądarki?')) { state = { open: [], closed: [] }; save(); render(); } };
  $('pp-csv').onclick = () => {
    const lines = ['mint,sygnal,wejscie,wyjscie,sekundy,stawka_sol,wynik'].concat(state.closed.map(p =>
      [p.mint, p.sig, new Date(p.entryTs).toISOString(), new Date(p.exitTs).toISOString(), Math.round((p.exitTs - p.entryTs) / 1000), p.stake, p.result.toFixed(4)].join(',')));
    const a = document.createElement('a'); a.href = URL.createObjectURL(new Blob([lines.join('\n')], { type: 'text/csv' })); a.download = 'papier.csv'; a.click();
  };
  document.addEventListener('click', e => {
    const en = e.target.closest('[data-enter]'), ex = e.target.closest('[data-exit]');
    if (en) enter(en.dataset.enter); if (ex) exit(+ex.dataset.exit);
  });
}
window.addEventListener('DOMContentLoaded', async () => {
  if (!$('pp-cand')) return;
  bindSettings(); await pollSolUsd(); await loadLaunches(); render(); tickCandidates();
  setInterval(loadLaunches, 15000); setInterval(tickCandidates, 8000); setInterval(tickOpen, 2000); setInterval(pollSolUsd, 120000);
});
})();
