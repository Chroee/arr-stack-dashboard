'use strict';
(() => {
  const $ = id => document.getElementById(id);
  const esc = v => String(v ?? '').replace(/[&<>"']/g, c => ({'&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;'}[c]));
  const POLL_MS = 5000;
  const STATUS_LABEL = {up: 'up', slow: 'slow', down: 'down', pending: 'checking', link: 'link'};

  let S = null;              // last /api/state
  let failures = 0;
  let cat = localStorage.getItem('hd.cat') || 'all';
  let q = '';
  let timer = null;
  const last = {};           // last HTML per region, to skip needless DOM writes

  /* ---------- formatting ---------- */
  const trim = (v, d) => { const s = v.toFixed(d); return d ? s.replace(/\.0+$/, '') : s; };
  const fmtN = v => trim(v, v >= 100 ? 0 : 1);
  function rate(bps) {
    if (bps == null) return ['–', ''];
    const u = ['b/s', 'Kb/s', 'Mb/s', 'Gb/s'];
    let i = 0;
    while (bps >= 1000 && i < u.length - 1) { bps /= 1000; i++; }
    return [i ? trim(bps, bps >= 10 ? 0 : 1) : String(Math.round(bps)), u[i]];
  }
  function pair(used, total, base) {
    const units = ['B', 'KB', 'MB', 'GB', 'TB', 'PB'];
    let i = 0, t = total;
    while (t >= base && i < units.length - 1) { t /= base; i++; }
    const f = Math.pow(base, i);
    return [fmtN(used / f), fmtN(total / f), units[i]];
  }
  function dur(s) {
    s = Math.max(0, Math.floor(s));
    const d = Math.floor(s / 86400), h = Math.floor(s % 86400 / 3600), m = Math.floor(s % 3600 / 60);
    return d ? `${d}d ${h}h` : h ? `${h}h ${m}m` : `${m}m`;
  }
  function ago(ts) {
    const s = (S ? S.now : Date.now() / 1000) - ts + (Date.now() / 1000 - fetchedAt);
    if (s < 60) return 'just now';
    if (s < 3600) return `${Math.floor(s / 60)} min ago`;
    if (s < 86400) return `${Math.floor(s / 3600)} h ago`;
    if (s < 86400 * 7) return `${Math.floor(s / 86400)} d ago`;
    return new Date(ts * 1000).toLocaleDateString([], {month: 'short', day: 'numeric'});
  }
  let fetchedAt = Date.now() / 1000;

  function set(id, html) {
    if (last[id] === html) return false;
    last[id] = html;
    $(id).innerHTML = html;
    return true;
  }
  function bar(id, pct, color) {
    const el = $(id);
    el.style.width = Math.max(0, Math.min(100, pct || 0)).toFixed(1) + '%';
    el.style.background = color || '';
  }
  const pctColor = p => p >= 90 ? 'var(--down)' : p >= 75 ? 'var(--warn)' : '';

  /* ---------- filtering ---------- */
  const catLabel = id => (S.categories.find(c => c.id === id) || {}).label || '';
  const matches = s => {
    if (!q) return true;
    const hay = `${s.name} ${s.desc} ${s.host} ${catLabel(s.category)} ${s.status}`.toLowerCase();
    return q.split(/\s+/).every(w => hay.includes(w));
  };
  const visible = () => S ? S.services.filter(s => (cat === 'all' || s.category === cat) && matches(s)) : [];

  /* ---------- rendering ---------- */
  function statusText(s) {
    if (s.status === 'warn') return `${s.issues.length} issue${s.issues.length === 1 ? '' : 's'}`;
    return STATUS_LABEL[s.status] || s.status;
  }
  function tooltip(s) {
    const lines = [`${s.name} — ${statusText(s)}`];
    if (s.latency != null) lines.push(`response ${s.latency} ms`);
    if (s.version) lines.push(`version ${String(s.version).replace(/^v/, '')}`);
    if (s.error) lines.push(s.error);
    for (const i of s.issues || []) lines.push('• ' + i.msg);
    return lines.join('\n');
  }

  function renderHeader() {
    const c = S.config;
    document.documentElement.style.setProperty('--accent', c.accent);
    $('title').textContent = c.title;
    $('subtitle').textContent = c.subtitle || ' ';

    const checked = S.services.filter(s => s.status !== 'link');
    const up = checked.filter(s => s.status !== 'down' && s.status !== 'pending').length;
    const down = checked.filter(s => s.status === 'down');
    const shaky = checked.some(s => s.status === 'slow' || s.status === 'warn');
    const pending = checked.some(s => s.status === 'pending');
    const offline = failures >= 2;
    $('pill-text').textContent = offline ? 'offline' : pending && !up ? 'checking…' : `${up}/${checked.length} up`;
    $('pill-dot').style.background = offline || down.length ? 'var(--down)' : shaky ? 'var(--warn)' : pending ? 'var(--muted)' : 'var(--up)';
    $('pill').title = offline ? 'Lost contact with the dashboard backend — retrying' : 'Check all services now';
    document.title = c.title + (down.length ? ` · ${down.length} down` : '');

    let msg = '', kind = '';
    if (offline) { msg = 'Can’t reach the dashboard backend. Showing the last data received; retrying every few seconds.'; kind = 'bad'; }
    else if (S.config_error) { msg = S.config_error + '\nThe dashboard keeps using the last config that loaded.'; kind = 'bad'; }
    else if (S.notice) { msg = S.notice; kind = 'info'; }
    const b = $('banner');
    b.hidden = !msg;
    b.textContent = msg;
    b.className = 'banner ' + kind;
  }

  function renderStats() {
    const y = S.system || {};
    const host = y.hostname ? ` · ${y.hostname}` : '';
    $('cpu-label').textContent = 'CPU' + host;
    $('cpu-val').textContent = y.cpu != null ? `${Math.round(y.cpu)}%` : '–';
    $('cpu-val').title = y.cores ? `${y.cores} cores` : '';
    bar('cpu-bar', y.cpu, pctColor(y.cpu));

    if (y.mem_total) {
      const [u, t, unit] = pair(y.mem_used, y.mem_total, 1024);
      set('mem-val', `${u} <small>/ ${t} ${unit}</small>`);
      const p = 100 * y.mem_used / y.mem_total;
      bar('mem-bar', p, pctColor(p));
    }

    $('net-label').textContent = 'Network' + (y.iface ? ` · ${y.iface}` : '');
    const [dn, du] = rate(y.rx_bps), [un, uu] = rate(y.tx_bps);
    set('net-val', y.rx_bps != null ? `↓ ${dn} <small>${du}</small>` : '–');
    $('net-sub').textContent = y.tx_bps != null ? `↑ ${un} ${uu}${S.config.wan ? ' · WAN ' + S.config.wan : ''}` : ' ';

    $('up-label').textContent = 'Uptime' + host;
    $('up-val').textContent = y.uptime != null ? dur(y.uptime + (Date.now() / 1000 - fetchedAt)) : '–';
    $('up-sub').textContent = y.load ? `load ${y.load.map(v => v.toFixed(2)).join(' · ')}` : ' ';
  }

  function renderChips() {
    const defs = [{id: 'all', label: 'All'}, ...S.categories];
    if (!defs.some(d => d.id === cat)) cat = 'all';
    const html = defs.length <= 2 ? '' : defs.map(d => {
      const n = S.services.filter(s => (d.id === 'all' || s.category === d.id) && matches(s)).length;
      return `<button type="button" class="chip" data-cat="${esc(d.id)}" aria-pressed="${d.id === cat}">${esc(d.label)} <span class="n">${n}</span></button>`;
    }).join('');
    set('chips', html);
  }

  function renderGrid() {
    const shown = visible();
    const target = S.config.new_tab ? ' target="_blank" rel="noopener noreferrer"' : '';
    const html = shown.map((s, i) => `
      <a class="svc${s.status === 'down' ? ' is-down' : ''}${q && i === 0 ? ' first-match' : ''}" href="${esc(s.url)}"${target} data-id="${esc(s.id)}" title="${esc(tooltip(s))}">
        <div class="svc-head">
          <div class="mono-tile" style="background:${esc(s.color)}">${esc(s.mono)}</div>
          <div class="svc-name"><b>${esc(s.name)}</b><span>${esc(s.desc)}</span></div>
        </div>
        <div class="svc-foot">
          <span class="host">${esc(s.host)}</span>
          ${s.status === 'link' ? '<span class="st">link ↗</span>' : `<span class="st ${esc(s.status)}"><i></i>${esc(statusText(s))}</span>`}
        </div>
      </a>`).join('');
    const focusedId = document.activeElement?.closest?.('#grid .svc')?.dataset.id;
    if (set('grid', html) && focusedId) $('grid').querySelector(`[data-id="${CSS.escape(focusedId)}"]`)?.focus();
    const empty = $('empty');
    empty.hidden = shown.length > 0;
    if (!shown.length) empty.textContent = q ? `No services match “${$('q').value.trim()}”.` : S.services.length ? 'Nothing in this category.' : 'No services yet — add some to config.yml.';
  }

  function renderDisks() {
    const html = S.disks.length ? S.disks.map(d => {
      if (d.error) return `<div class="disk"><div class="disk-h"><span>${esc(d.label)}</span><span>${esc(d.path)}</span></div><div class="disk-err">${esc(d.error)}</div></div>`;
      const p = 100 * d.used / d.total, [u, t, unit] = pair(d.used, d.total, 1000);
      return `<div class="disk ${p >= 90 ? 'bad' : p >= 75 ? 'warn' : ''}" title="${esc(d.path)} · ${p.toFixed(1)}% used">
        <div class="disk-h"><span>${esc(d.label)}</span><span>${u} / ${t} ${unit}</span></div>
        <div class="track"><div class="fill" style="width:${p.toFixed(1)}%"></div></div></div>`;
    }).join('') : '<div class="none">No drives listed. Add them under <code>disks:</code> in config.yml.</div>';
    set('disks', html);
  }

  function renderActivity() {
    const html = S.activity.length ? S.activity.map(e => `
      <div class="ev"><span class="d ${esc(e.level)}"></span><div class="ev-body"><span>${esc(e.text)}</span><span class="meta">${esc(ago(e.ts))} · ${esc(e.source)}</span></div></div>`).join('')
      : '<div class="none">Nothing yet. Status changes show up here, plus downloads and imports from any *arr app with an <code>api_key</code>.</div>';
    set('activity', html);
  }

  function render() {
    if (!S) return;
    renderHeader();
    renderStats();
    renderChips();
    renderGrid();
    renderDisks();
    renderActivity();
  }

  /* ---------- data ---------- */
  async function load() {
    clearTimeout(timer);
    const ac = new AbortController(), t = setTimeout(() => ac.abort(), 8000);
    try {
      const r = await fetch('api/state', {cache: 'no-store', signal: ac.signal});
      if (!r.ok) throw new Error('HTTP ' + r.status);
      S = await r.json();
      fetchedAt = Date.now() / 1000;
      failures = 0;
    } catch {
      failures++;
    } finally {
      clearTimeout(t);
    }
    render();
    if (!S && failures >= 2) { $('pill-text').textContent = 'offline'; $('pill-dot').style.background = 'var(--down)'; }
    if (!document.hidden) timer = setTimeout(load, failures ? Math.min(30000, POLL_MS * failures) : POLL_MS);
  }

  async function checkNow() {
    const pill = $('pill');
    pill.classList.add('busy');
    try { await fetch('api/refresh', {cache: 'no-store'}); } catch {}
    // Results land within a few seconds; poll a little faster meanwhile.
    for (const ms of [1200, 2500, 5000]) setTimeout(load, ms);
    setTimeout(() => pill.classList.remove('busy'), 5000);
  }

  /* ---------- interaction ---------- */
  const input = $('q');
  input.addEventListener('input', () => {
    q = input.value.trim().toLowerCase();
    if (S) { renderChips(); renderGrid(); }
  });
  input.addEventListener('keydown', e => {
    if (e.key === 'Enter') {
      const first = $('grid').querySelector('.svc');
      if (first) { e.preventDefault(); first.click(); }
    } else if (e.key === 'Escape') {
      if (input.value) { input.value = ''; input.dispatchEvent(new Event('input')); }
      else input.blur();
    } else if (e.key === 'ArrowDown') {
      const first = $('grid').querySelector('.svc');
      if (first) { e.preventDefault(); first.focus(); }
    }
  });
  document.addEventListener('keydown', e => {
    const typing = /^(INPUT|TEXTAREA|SELECT)$/.test(document.activeElement?.tagName) || document.activeElement?.isContentEditable;
    if ((e.key === '/' && !typing) || ((e.metaKey || e.ctrlKey) && e.key.toLowerCase() === 'k')) {
      e.preventDefault();
      input.focus();
      input.select();
    } else if (e.key === 'Escape' && !typing && q) {
      input.value = ''; input.dispatchEvent(new Event('input'));
    } else if (/^Arrow(Up|Down|Left|Right)$/.test(e.key) && document.activeElement?.matches?.('#grid .svc')) {
      // Move between tiles with the arrow keys, following the grid's columns.
      const tiles = [...$('grid').querySelectorAll('.svc')], i = tiles.indexOf(document.activeElement);
      const cols = getComputedStyle($('grid')).gridTemplateColumns.split(' ').length;
      const step = {ArrowLeft: -1, ArrowRight: 1, ArrowUp: -cols, ArrowDown: cols}[e.key];
      const next = tiles[i + step];
      e.preventDefault();
      if (next) next.focus(); else if (e.key === 'ArrowUp' && i < cols) input.focus();
    }
  });
  $('chips').addEventListener('click', e => {
    const b = e.target.closest('.chip');
    if (!b) return;
    cat = b.dataset.cat;
    localStorage.setItem('hd.cat', cat);
    renderChips();
    renderGrid();
  });
  $('pill').addEventListener('click', checkNow);
  document.addEventListener('visibilitychange', () => { if (!document.hidden) load(); });
  // Keep relative times and uptime ticking between polls.
  setInterval(() => { if (S && !document.hidden) { renderStats(); renderActivity(); } }, 30000);

  load();
})();
