'use strict';
// Okno „Hľadať v obsahu programov“ – ObsahApi v app.py, hľadanie beží v obsah.py (vlákna, zastaviteľné).
// Postup: zostaví sa výber (skupiny, zákazník, obdobie, vlastník) -> odhad (koľko súborov / MB) ->
// pri veľkom výbere potvrdenie -> start -> poll každých 250 ms (nové nálezy + priebeh).

let api = null;
let init = null;
let sel = { customer_id: null, job_id: null };   // vybraný z návrhov (inak sa hľadá podľa písaného textu)
let selLabel = '';
let hits = [];
let selIdx = -1;
let next = 0;
let timer = null;
let running = false;
let estTimer = null;
let sugIdx = -1;
let sugItems = [];
let hlRx = null;
let marks = [];    // indexy nálezov označených na porovnanie (Ctrl+klik): [A, B]

const $ = (id) => document.getElementById(id);
const esc = (s) => String(s ?? '').replace(/[&<>"']/g, (c) => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));
const GKEY = 'lupa.obsah.groups';

function msg(t) { $('obMsg').textContent = t || ''; }
function debounce(fn, ms) { let t; return (...a) => { clearTimeout(t); t = setTimeout(() => fn(...a), ms); }; }
function fmtMb(mb) { return mb >= 1024 ? `${(mb / 1024).toFixed(1)} GB` : `${Math.round(mb)} MB`; }
function nf(n) { return Number(n).toLocaleString('sk-SK'); }

function groupsOn() {
  return [...document.querySelectorAll('.ob-g[aria-pressed="true"]')].map((b) => b.dataset.key);
}

function params() {
  const p = {
    q: $('obQ').value.trim(),
    regex: document.querySelector('input[name="obMode"]:checked').value === 'regex',
    case: $('obCase').checked,
    groups: groupsOn(),
    days: Number($('obDays').value) || 0,
    owner: $('obMine').checked ? init.owner : '',
    odladene: $('obOdl').checked,
  };
  const text = $('obScope').value.trim();
  if (sel.job_id || sel.customer_id) {
    if (text === selLabel) { p.customer_id = sel.customer_id; p.job_id = sel.job_id; } else { p.scope_text = text; }
  } else if (text) {
    p.scope_text = text;
  }
  return p;
}

// --- skupiny ------------------------------------------------------------------
function buildGroups() {
  let on;
  try { on = JSON.parse(localStorage.getItem(GKEY) || 'null'); } catch (e) { on = null; }
  if (!Array.isArray(on) || !on.length) on = [init.groups[0].key];
  $('obGroups').innerHTML = init.groups.map((g) =>
    `<button type="button" class="ob-g" data-key="${g.key}" aria-pressed="${on.includes(g.key)}" title="Prípony: ${esc(g.exts.map((e) => '.' + e).join(' '))}">${esc(g.label)} <small>${esc(g.exts.map((e) => '.' + e).join(' '))}</small></button>`
  ).join('');
  document.querySelectorAll('.ob-g').forEach((b) => {
    b.onclick = () => {
      b.setAttribute('aria-pressed', b.getAttribute('aria-pressed') === 'true' ? 'false' : 'true');
      localStorage.setItem(GKEY, JSON.stringify(groupsOn()));
      updateEstimate();
    };
  });
}

// --- odhad -----------------------------------------------------------------------
async function updateEstimate() {
  const el = $('obEst');
  if (!groupsOn().length) { el.className = 'ob-est warn'; el.textContent = 'Vyber aspoň jednu skupinu programov.'; return null; }
  const e = await api.estimate(params());
  let t = `Prehľadá sa ${nf(e.files)} súborov (${fmtMb(e.mb)}).`;
  if (e.skipped) t += ` ${nf(e.skipped)} súborov nad ${init.max_mb} MB sa preskočí.`;
  el.className = 'ob-est' + (e.confirm ? ' warn' : '');
  el.textContent = t + (e.confirm ? ' Hľadanie môže trvať dlho – zúž ho zákazníkom.' : '');
  return e;
}
const updateEstimateSoon = debounce(updateEstimate, 250);

// --- zákazník / zákazka (návrhy) ---------------------------------------------------
function hideSug() { $('obSug').hidden = true; sugIdx = -1; }
async function showSug() {
  const q = $('obScope').value.trim();
  if (q === selLabel || q.length < 2) { hideSug(); return; }
  sugItems = await api.suggest(q);
  if (!sugItems.length) { hideSug(); return; }
  $('obSug').innerHTML = sugItems.map((s, i) => `<div data-i="${i}"><span>${esc(s.label)}</span><small>${s.kind}</small></div>`).join('');
  $('obSug').hidden = false;
  sugIdx = -1;
  $('obSug').querySelectorAll('div').forEach((d) => { d.onmousedown = (e) => { e.preventDefault(); pickSug(Number(d.dataset.i)); }; });
}
const showSugSoon = debounce(showSug, 200);
function pickSug(i) {
  const s = sugItems[i];
  if (!s) return;
  sel = { customer_id: s.customer_id, job_id: s.job_id };
  selLabel = s.label;
  $('obScope').value = s.label;
  hideSug();
  updateEstimate();
}
function moveSug(d) {
  const rows = [...$('obSug').querySelectorAll('div')];
  if (!rows.length) return;
  sugIdx = (sugIdx + d + rows.length) % rows.length;
  rows.forEach((r, i) => r.classList.toggle('on', i === sugIdx));
  rows[sugIdx].scrollIntoView({ block: 'nearest' });
}

// Kontext z hlavného okna Lupy (vybraný zákazník / zákazka v strome)
async function aplikujKontext() {
  init = await api.get_init();
  const c = init.ctx || {};
  if (c.label) {
    sel = { customer_id: c.customer_id || null, job_id: c.job_id || null };
    selLabel = c.label;
    $('obScope').value = c.label;
  }
  else if (c.q) { sel = { customer_id: null, job_id: null }; selLabel = ''; $('obScope').value = ''; }   // hľadanie nástroja: celé L:\
  if (c.q) { $('obQ').value = c.q; $('obQ').focus(); $('obQ').select(); }
  updateEstimate();
}
window.aplikujKontext = aplikujKontext;

// --- hľadanie ------------------------------------------------------------------------
function highlight(text) {
  const t = String(text ?? '');
  if (!hlRx) return esc(t);
  let out = '';
  let last = 0;
  hlRx.lastIndex = 0;
  let m;
  let guard = 0;
  while ((m = hlRx.exec(t)) && guard++ < 50) {
    if (m[0] === '') { hlRx.lastIndex++; continue; }
    out += esc(t.slice(last, m.index)) + '<mark>' + esc(m[0]) + '</mark>';
    last = m.index + m[0].length;
  }
  return out + esc(t.slice(last));
}

function makeHl(p) {
  try {
    hlRx = new RegExp(p.regex ? p.q : p.q.replace(/[.*+?^${}()|[\]\\]/g, '\\$&'), p.case ? 'g' : 'gi');
  } catch (e) { hlRx = null; }
}

function rowHtml(h, i) {
  return `<tr data-i="${i}" title="${esc(h.path)}"><td>${esc(h.customer)}</td><td>${esc(h.job)}</td>` +
    `<td>${esc(h.name)}</td><td class="r">${h.line}</td><td class="t">${highlight(h.text)}</td></tr>`;
}

function setRunning(r) {
  running = r;
  $('obGo').disabled = r;
  $('obStop').disabled = !r;
}

async function go() {
  if (running) return;
  const p = params();
  if (!p.q) { msg('Zadaj hľadaný text.'); $('obQ').focus(); return; }
  if (!p.groups.length) { msg('Vyber aspoň jednu skupinu programov.'); return; }
  const e = await api.estimate(p);
  if (!e.files) { msg('Pre tento výber nie sú žiadne súbory.'); return; }
  if (e.confirm) {
    const ok = await confirmDlg(`Prehľadá sa <b>${nf(e.files)} súborov (${fmtMb(e.mb)})</b> priamo na sieťovom disku. Môže to trvať niekoľko minút. Hľadanie môžeš kedykoľvek zastaviť.<br><br>Chceš pokračovať?`);
    if (!ok) return;
  }
  makeHl(p);
  const r = await api.start(p);
  if (!r.ok) { msg(r.error); return; }
  hits = []; next = 0; selIdx = -1; marks = [];
  applyMarks();
  $('obCtx').hidden = true;
  $('obRows').innerHTML = '';
  $('obEmpty').hidden = true;
  $('obProg').hidden = false;
  msg('');
  enableActions();
  setRunning(true);
  poll();
}

async function poll() {
  clearTimeout(timer);
  const s = await api.poll(next);
  if (s.hits.length) {
    const start = hits.length;
    hits.push(...s.hits);
    $('obRows').insertAdjacentHTML('beforeend', s.hits.map((h, k) => rowHtml(h, start + k)).join(''));
    if (marks.length) applyMarks();
  }
  next = s.next;
  const pct = s.total ? Math.round((s.scanned / s.total) * 100) : 100;
  $('obFill').style.width = pct + '%';
  let t = `${nf(s.scanned)} / ${nf(s.total)} súborov · ${nf(hits.length)} nálezov v ${nf(s.files_with_hits)} súboroch · ${s.seconds} s`;
  if (s.errors) t += ` · ${nf(s.errors)} súborov sa nedalo prečítať`;
  if (s.done) {
    if (s.limit) t += ` · dosiahnutý limit ${nf(init.max_hits)} nálezov, spresni hľadanie`;
    else if (s.stopped) t += ' · zastavené';
    else t += ' · hotovo';
    setRunning(false);
    if (!hits.length) { $('obEmpty').textContent = 'Nič sa nenašlo.'; $('obEmpty').hidden = false; }
  } else {
    timer = setTimeout(poll, 250);
  }
  $('obProgT').textContent = t;
}

function stop() {
  if (running) api.stop();
}

// --- výber riadka a akcie ---------------------------------------------------------------
function applyMarks() {
  document.querySelectorAll('#obRows tr').forEach((tr) => {
    const k = marks.indexOf(Number(tr.dataset.i));
    if (k < 0) { tr.removeAttribute('data-mark'); tr.firstElementChild.removeAttribute('data-m'); }
    else { tr.dataset.mark = 'AB'[k]; tr.firstElementChild.dataset.m = 'AB'[k]; }
  });
  $('obCmp').disabled = marks.length !== 2;
  $('obCmp').title = marks.length === 2
    ? `Porovnať v NC Editore: A ${hits[marks[0]].name}  ↔  B ${hits[marks[1]].name}`
    : 'Ctrl+klik označí dva nálezy (A, B) – potom ich súbory porovná v NC Editore';
}
function toggleMark(i) {
  const k = marks.indexOf(i);
  if (k >= 0) marks.splice(k, 1);
  else { marks.push(i); if (marks.length > 2) marks.shift(); }     // tretí označený nahradí najstarší
  applyMarks();
}
async function compareMarked() {
  if (marks.length !== 2) return;
  const [a, b] = marks.map((i) => hits[i]);
  if (a.file_id === b.file_id) { msg('Označ dva rôzne súbory (oba nálezy sú z toho istého).'); return; }
  const r = await api.compare_in_editor([a.file_id, b.file_id], [a.line, b.line]);
  msg(r.ok ? (r.warn || `Porovnanie otvorené: A ${a.name} ↔ B ${b.name}`) : r.error);
}

function enableActions() {
  const on = selIdx >= 0;
  ['obEditor', 'obOpen', 'obTree', 'obFolder', 'obTc', 'obCopy'].forEach((id) => { $(id).disabled = !on; });
}
let ctxTok = 0;
const ctxSoon = debounce(showContext, 70);
async function showContext() {
  const h = cur();
  const box = $('obCtx');
  if (!h) { box.hidden = true; return; }
  const tok = ++ctxTok;
  const r = await api.context(h.file_id, h.line, 5);
  if (tok !== ctxTok) return;      // medzitým sa vybralo iné
  box.hidden = false;
  $('obCtxH').textContent = `${h.path}  ·  riadok ${h.line}` + (r.ok && r.total ? ` z ${nf(r.total)}` : '');
  if (!r.ok) { $('obCtxB').innerHTML = `<div><span class="n"></span><span>${esc(r.error)}</span></div>`; return; }
  if (!r.lines.length) { $('obCtxB').innerHTML = '<div><span class="n"></span><span>Riadok už v súbore nie je (súbor sa zmenil od skenu).</span></div>'; return; }
  $('obCtxB').innerHTML = r.lines.map(([n, t]) => {
    const klass = n === h.line ? 'cur' : (hlRx && hlRx.test(t) ? 'hit' : '');
    if (hlRx) hlRx.lastIndex = 0;
    return `<div class="${klass}"><span class="n">${n}</span><span>${highlight(t)}</span></div>`;
  }).join('');
  const el = $('obCtxB').querySelector('.cur');
  if (el) el.scrollIntoView({ block: 'center' });
}

function selectRow(i) {
  selIdx = i;
  document.querySelectorAll('#obRows tr.sel').forEach((r) => r.classList.remove('sel'));
  const tr = document.querySelector(`#obRows tr[data-i="${i}"]`);
  if (tr) { tr.classList.add('sel'); tr.scrollIntoView({ block: 'nearest' }); }
  enableActions();
  ctxSoon();
}
const cur = () => hits[selIdx];
async function act(fn) {
  const h = cur();
  if (!h) return;
  const r = await fn(h);
  if (r && r.ok === false) msg(r.error);
}

// Rýchly náhľad programu (medzerník) na nájdenom riadku: okno okolo nálezu, nález zvýraznený, hľadaný text označený
let qpHit = null;
function qpRiadok(t) {
  const i = t.indexOf(';');
  const kod = i >= 0 ? t.slice(0, i) : t;
  return highlight(kod) + (i >= 0 ? `<span class="c">${highlight(t.slice(i))}</span>` : '');
}

async function openPreview() {
  const h = cur();
  if (!h) return;
  const r = await api.preview(h.file_id, h.line);
  if (!r.ok) { msg(r.error); return; }
  qpHit = h;
  $('obQpName').textContent = `${r.name}  ·  nález na riadku ${h.line}`;
  $('obQpPath').textContent = r.path;
  $('obQpBody').innerHTML = r.lines.map((t, i) => {
    const n = r.first + i;
    return `<div class="ln${n === h.line ? ' hit' : ''}"><span class="n">${n}</span><span>${qpRiadok(t)}</span></div>`;
  }).join('');
  $('obQpFoot').textContent = r.more ? `Zobrazených ${r.lines.length.toLocaleString('sk-SK')} riadkov okolo nálezu – celý program otvor v NC Editore.`
    : `${r.lines.length.toLocaleString('sk-SK')} riadkov`;
  $('obQp').hidden = false;
  const el = $('obQpBody').querySelector('.hit');
  if (el) el.scrollIntoView({ block: 'center' });
}

function closePreview() {
  $('obQp').hidden = true;
  $('obQpBody').innerHTML = '';
  qpHit = null;
}

// NC Editor na nájdenom riadku (bez NC Editora sa súbor otvorí predvoleným programom)
async function openEditor() {
  const h = cur();
  if (!h) return;
  const r = await api.open_in_editor(h.file_id, h.line);
  if (r.ok === false) msg(r.error);
  else if (r.note) msg(r.note + ' Súbor sa otvoril predvoleným programom.');
  else if (!r.line) msg('Tento NC Editor ešte nevie otvoriť riadok – súbor sa otvoril od začiatku (aktualizuj NC Editor).');
  else msg(`Otvorené v NC Editore, riadok ${h.line}`);
}

// --- potvrdzovací dialóg ------------------------------------------------------------------
function confirmDlg(html) {
  return new Promise((resolve) => {
    $('obDlgM').innerHTML = html;
    $('obDlg').hidden = false;
    $('obDlgYes').focus();
    const done = (v) => { $('obDlg').hidden = true; resolve(v); };
    $('obDlgYes').onclick = () => done(true);
    $('obDlgNo').onclick = () => done(false);
  });
}

async function boot() {
  api = window.pywebview.api;
  init = await api.get_init();
  try { $('obTc').hidden = !(await api.tc_dostupny()); } catch (_) { $('obTc').hidden = true; }
  buildGroups();
  const c = init.ctx || {};
  if (c.label) {
    sel = { customer_id: c.customer_id || null, job_id: c.job_id || null };
    selLabel = c.label;
    $('obScope').value = c.label;
  }
  if (c.q) { $('obQ').value = c.q; $('obQ').focus(); $('obQ').select(); }
  $('obQ').addEventListener('keydown', (e) => { if (e.key === 'Enter') go(); });
  $('obGo').onclick = go;
  $('obStop').onclick = stop;
  $('obScope').addEventListener('input', () => {
    if ($('obScope').value.trim() !== selLabel) { sel = { customer_id: null, job_id: null }; }
    showSugSoon();
    updateEstimateSoon();
  });
  $('obScope').addEventListener('keydown', (e) => {
    if (e.key === 'ArrowDown') { e.preventDefault(); moveSug(1); }
    else if (e.key === 'ArrowUp') { e.preventDefault(); moveSug(-1); }
    else if (e.key === 'Enter') {
      if (!$('obSug').hidden && sugIdx >= 0) { e.preventDefault(); pickSug(sugIdx); } else { hideSug(); go(); }
    } else if (e.key === 'Escape' && !$('obSug').hidden) { e.stopPropagation(); hideSug(); }
  });
  $('obScope').addEventListener('blur', () => setTimeout(hideSug, 150));
  $('obOdl').checked = localStorage.getItem('lupa.obsah.odl') === '1';
  $('obOdl').addEventListener('change', () => { localStorage.setItem('lupa.obsah.odl', $('obOdl').checked ? '1' : '0'); updateEstimate(); });
  ['obDays', 'obMine'].forEach((id) => $(id).addEventListener('change', updateEstimate));
  document.querySelectorAll('input[name="obMode"]').forEach((r) => r.addEventListener('change', () => { $('obQ').placeholder = r.value === 'regex' && r.checked ? 'Regulárny výraz, napr. TOOL CALL (12|13)' : 'Hľadaný text v NC programoch, napr. TOOL CALL 25 alebo M6'; }));
  $('obRows').addEventListener('click', (e) => {
    const tr = e.target.closest('tr');
    if (!tr) return;
    if (e.ctrlKey) toggleMark(Number(tr.dataset.i));
    selectRow(Number(tr.dataset.i));
  });
  $('obCmp').onclick = compareMarked;
  $('obRows').addEventListener('dblclick', (e) => { const tr = e.target.closest('tr'); if (tr) { selectRow(Number(tr.dataset.i)); openEditor(); } });
  $('obEditor').onclick = openEditor;
  $('obOpen').onclick = () => act((h) => api.open_file(h.file_id));
  $('obTree').onclick = () => act((h) => api.show_in_tree(h.file_id));
  $('obFolder').onclick = () => act((h) => api.open_folder(h.file_id));
  $('obTc').onclick = () => act((h) => api.open_in_tc(h.file_id));
  $('obCopy').onclick = () => act(async (h) => { const r = await api.copy_text(h.path); msg(r.ok ? 'Cesta skopírovaná' : r.error); return r; });
  $('obClose').onclick = () => api.close();
  $('obQpClose').onclick = closePreview;
  $('obQpEditor').onclick = async () => {
    if (!qpHit) return;
    const r = await api.open_in_editor(qpHit.file_id, qpHit.line);
    if (r && r.ok === false) msg(r.error);
  };
  $('obQp').addEventListener('mousedown', (e) => { if (e.target === $('obQp')) closePreview(); });
  document.addEventListener('keydown', (e) => {
    if (!$('obQp').hidden && (e.key === 'Escape' || e.key === ' ')) { e.preventDefault(); e.stopPropagation(); closePreview(); return; }
    if (e.key === 'Escape' && !$('obDlg').hidden) { $('obDlgNo').click(); return; }
    if (e.key === ' ' && !['INPUT', 'SELECT', 'TEXTAREA'].includes(document.activeElement.tagName) && $('obDlg').hidden && selIdx >= 0) {
      e.preventDefault();
      openPreview();
      return;
    }
    if (e.key === 'Escape') { if (running) stop(); else api.close(); return; }
    const inField = ['INPUT', 'SELECT'].includes(document.activeElement.tagName);
    if (!inField && hits.length) {
      if (e.key === 'ArrowDown') { e.preventDefault(); selectRow(Math.min(hits.length - 1, selIdx + 1)); }
      else if (e.key === 'ArrowUp') { e.preventDefault(); selectRow(Math.max(0, selIdx - 1)); }
      else if (e.key === 'Enter' && selIdx >= 0) openEditor();
    }
  });
  $('obQ').focus();
  updateEstimate();
}

window.addEventListener('pywebviewready', boot);
