/* VideoGrabber v5.0 — 前端主逻辑
 * 结构：图标水合 → 主题 → 状态/配置 → 解析 → 队列（增量渲染，无闪烁）→ 爬虫控制台 → 历史 → 工具
 */
(() => {
  'use strict';

  const $ = (s, r = document) => r.querySelector(s);
  const $$ = (s, r = document) => Array.from(r.querySelectorAll(s));
  const esc = (s) => String(s == null ? '' : s).replace(/[&<>"']/g, (c) => (
    { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));
  const fmtBytes = (n) => {
    n = Number(n) || 0;
    if (n <= 0) return '0 B';
    const u = ['B', 'KB', 'MB', 'GB', 'TB'];
    let i = 0;
    while (n >= 1024 && i < u.length - 1) { n /= 1024; i++; }
    return (i === 0 ? n.toFixed(0) : n.toFixed(n < 10 ? 2 : 1)) + ' ' + u[i];
  };
  const fmtSpeed = (n) => (Number(n) > 0 ? fmtBytes(n) + '/s' : '—');
  const fmtEta = (s) => {
    s = Number(s) || 0;
    if (s <= 0) return '—';
    if (s < 60) return Math.round(s) + 's';
    const m = Math.floor(s / 60), r = Math.round(s % 60);
    if (m < 60) return m + 'm' + (r ? r + 's' : '');
    return Math.floor(m / 60) + 'h' + (m % 60) + 'm';
  };
  const fmtDur = (s) => {
    s = Number(s) || 0;
    if (!s) return '';
    const m = Math.floor(s / 60), sec = Math.round(s % 60);
    return (m < 60 ? m + ':' + String(sec).padStart(2, '0')
      : Math.floor(m / 60) + ':' + String(m % 60).padStart(2, '0') + ':' + String(sec).padStart(2, '0'));
  };
  const api = async (url, opt = {}) => {
    const r = await fetch(url, {
      headers: { 'Content-Type': 'application/json' },
      ...opt,
      body: opt.body ? JSON.stringify(opt.body) : undefined,
    });
    const ct = r.headers.get('content-type') || '';
    if (!ct.includes('application/json')) throw new Error('HTTP ' + r.status);
    return r.json();
  };

  // ---------------------------------------------------------------- 图标
  function hydrateIcons(root = document) {
    $$('[data-icon]', root).forEach((el) => {
      const name = el.getAttribute('data-icon');
      if (!name || el.dataset.iconDone) return;
      const svg = window.icon ? window.icon(name, 16) : '';
      if (svg) { el.innerHTML = svg; el.dataset.iconDone = '1'; }
    });
  }
  const I = (name, size = 15) => (window.icon ? window.icon(name, size) : '');

  // ---------------------------------------------------------------- 主题
  const THEMES = ['dark', 'light', 'auto'];
  const THEME_ICON = { dark: 'moon', light: 'sun', auto: 'monitor' };
  function applyTheme(mode) {
    const eff = mode === 'auto'
      ? (window.matchMedia('(prefers-color-scheme: light)').matches ? 'light' : 'dark')
      : mode;
    document.documentElement.setAttribute('data-theme', eff);
    localStorage.setItem('vg-theme', mode);
    const b = $('#themeBtn');
    if (b) b.innerHTML = I(THEME_ICON[mode] || 'moon', 17);
  }
  function cycleTheme() {
    const cur = localStorage.getItem('vg-theme') || 'dark';
    const next = THEMES[(THEMES.indexOf(cur) + 1) % THEMES.length];
    applyTheme(next);
    const cfg = state.config || {};
    cfg.theme = next;
    state.config = cfg;
    api('/api/config', { method: 'POST', body: { theme: next } }).catch(() => {});
    toast(next === 'auto' ? '跟随系统主题' : (next === 'light' ? '浅色主题' : '深色主题'));
  }

  // ---------------------------------------------------------------- 状态
  const state = {
    config: null,
    tasks: new Map(),
    taskOrder: [],
    parsed: [],
    selected: new Set(),
    qsel: new Map(),
    autoQuality: 'best',
    history: [],
    siteFilter: '',
    historyQuery: '',
    crawlerOpen: true,
    paused: false,
    lastParseAt: 0,
    watching: false,
    lastClip: '',
    paletteIndex: 0,
    lastCrawler: null,
  };

  // ---------------------------------------------------------------- Toast
  function toast(msg, kind = '', action = null) {
    const stack = $('#toastStack');
    if (!stack) return;
    const el = document.createElement('div');
    el.className = 'toast ' + (kind || '');
    el.innerHTML = `<span>${esc(msg)}</span>`;
    if (action) {
      const b = document.createElement('button');
      b.className = 't-action';
      b.textContent = action.label;
      b.onclick = () => { action.run(); el.remove(); };
      el.appendChild(b);
    }
    stack.appendChild(el);
    setTimeout(() => { el.style.opacity = '0'; el.style.transform = 'translateY(6px)'; }, 3600);
    setTimeout(() => el.remove(), 4200);
  }

  window.toast = toast;

  // ---------------------------------------------------------------- 配置
  async function loadStatus() {
    const d = await api('/api/status');
    state.config = d.config || {};
    applyConfig(state.config);
    $('#ytdlpVer') && ($('#ytdlpVer').textContent = d.yt_dlp || '—');
    $('#ffmpegState') && ($('#ffmpegState').textContent = d.ffmpeg ? '已内置' : '缺失');
    $('#appVer') && ($('#appVer').textContent = d.version || '—');
    $('#enginePill') && ($('#enginePill').textContent = 'yt-dlp ' + (d.yt_dlp || '—'));
    state.paused = !!d.stats?.paused;
    renderPauseBtn();
    return d;
  }

  function applyConfig(c) {
    if (!c) return;
    const set = (id, v) => { const el = $('#' + id); if (el) el.value = v; };
    set('downloadDir', c.download_dir || '');
    set('concurrent', c.concurrent ?? 3);
    set('fragments', c.fragments ?? 4);
    set('speedLimit', c.speed_limit ?? 0);
    set('maxRetries', c.max_retries ?? 4);
    set('domainLimit', (c.domain_limits && c.domain_limits.bilibili) ?? 3);
    set('proxy', c.proxy || '');
    set('updateMirror', c.update_mirror || '');
    set('cookiesBrowser', c.cookies_browser || '');
    set('cookiesFile', c.cookies_file || '');
    const chk = (id, v) => { const el = $('#' + id); if (el) el.checked = !!v; };
    chk('preferH264', c.prefer_h264 !== false);
    chk('subtitles', c.subtitles);
    chk('autoOpen', c.auto_open);
    chk('notify', c.notify !== false);
    chk('aria2Enabled', !!c.aria2_enabled);
    set('aria2MinSplit', c.aria2_min_split || '1M');
    set('aria2Extra', c.aria2_extra || '');
    chk('autoParse', c.auto_parse !== false);
    chk('clipboardWatch', c.clipboard_watch);
    chk('crawlerThrottle', c.autothrottle !== false);
    set('autoQuality', c.auto_quality || 'best');
    state.autoQuality = c.auto_quality || 'best';
    const txt = (id, v) => { const el = $('#' + id); if (el) el.textContent = v; };
    txt('concurrentVal', c.concurrent ?? 3);
    txt('fragmentsVal', c.fragments ?? 4);
    txt('speedLimitVal', !c.speed_limit ? '不限' : c.speed_limit + ' MB/s');
    txt('maxRetriesVal', c.max_retries ?? 4);
    txt('domainLimitVal', (c.domain_limits && c.domain_limits.bilibili) ?? 3);
    set('aria2Conn', c.aria2_conn ?? 9);
    set('aria2Split', c.aria2_split ?? 9);
    set('aria2Speed', c.aria2_speed ?? 0);
    txt('aria2ConnVal', c.aria2_conn ?? 9);
    txt('aria2SplitVal', c.aria2_split ?? 9);
    txt('aria2SpeedVal', c.aria2_speed ? c.aria2_speed + ' MB/s' : '不限');
    if (c.theme && c.theme !== (localStorage.getItem('vg-theme') || 'dark')) applyTheme(c.theme);
    state.watching = !!c.clipboard_watch;
  }

  function readConfig() {
    const v = (id) => { const el = $('#' + id); return el ? el.value : ''; };
    const c = (id) => { const el = $('#' + id); return el ? el.checked : false; };
    return {
      download_dir: v('downloadDir').trim(),
      concurrent: Number(v('concurrent')) || 3,
      fragments: Number(v('fragments')) || 4,
      speed_limit: Number(v('speedLimit')) || 0,
      max_retries: Number(v('maxRetries')),
      domain_limits: { bilibili: Number(v('domainLimit')) || 3 },
      proxy: v('proxy').trim(),
      update_mirror: v('updateMirror').trim(),
      cookies_browser: v('cookiesBrowser'),
      cookies_file: v('cookiesFile').trim(),
      prefer_h264: c('preferH264'),
      subtitles: c('subtitles'),
      auto_open: c('autoOpen'),
      notify: c('notify'),
      turbo: c('aria2Enabled'),
      aria2_enabled: c('aria2Enabled'),
      aria2_conn: Number(v('aria2Conn')) || 9,
      aria2_split: Number(v('aria2Split')) || 9,
      aria2_speed: Number(v('aria2Speed')) || 0,
      aria2_min_split: v('aria2MinSplit') || '1M',
      aria2_extra: v('aria2Extra').trim(),
      auto_parse: c('autoParse'),
      clipboard_watch: c('clipboardWatch'),
      autothrottle: c('crawlerThrottle'),
      auto_quality: v('autoQuality') || 'best',
    };
  }

  async function saveConfig(silent = false) {
    const body = readConfig();
    if (!body.download_dir) delete body.download_dir;
    const d = await api('/api/config', { method: 'POST', body });
    state.config = d.config;
    state.autoQuality = d.config.auto_quality || 'best';
    state.watching = !!d.config.clipboard_watch;
    if (!silent) toast('设置已保存');
    return d.config;
  }

  // ---------------------------------------------------------------- 统计
  async function loadStats() {
    try {
      const d = await api('/api/stats');
      $('#statToday') && ($('#statToday').textContent = d.today || 0);
      $('#statTotal') && ($('#statTotal').textContent = d.total || 0);
      $('#statBytes') && ($('#statBytes').textContent = fmtBytes(d.total_bytes));
      const q = d.queue || {};
      const busy = (q.active || 0) + (q.queued || 0);
      $('#statQueue') && ($('#statQueue').textContent = q.paused ? '已暂停' : (busy ? busy + ' 个等待' : '空闲'));
    } catch (e) { /* ignore */ }
  }

  // ---------------------------------------------------------------- 解析
  function skeleton() {
    const wrap = $('#parseList');
    wrap.innerHTML = '';
    for (let i = 0; i < 2; i++) {
      const d = document.createElement('div');
      d.className = 'sk-card';
      d.innerHTML = '<div class="thumb-sk"></div><div style="flex:1"><div class="line w60"></div><div class="line w40"></div></div>';
      wrap.appendChild(d);
    }
  }

  async function doParse() {
    const text = ($('#urlInput').value || '').trim();
    if (!text) { toast('先粘贴链接', 'err'); $('#urlInput').focus(); return; }
    const btn = $('#parseBtn');
    const spin = btn.querySelector('.spinner');
    btn.disabled = true;
    if (spin) spin.hidden = false;
    skeleton();
    $('#parseSection').hidden = false;
    try {
      const d = await api('/api/parse', { method: 'POST', body: { text } });
      state.parsed = d.items || [];
      state.selected = new Set(state.parsed.map((_, i) => i));
      state.qsel = new Map();
      renderParsed();
      renderParseErrors(d.errors || []);
      state.lastParseAt = Date.now();
      if (!state.parsed.length && !(d.errors || []).length) toast('没有解析到视频', 'err');
    } catch (e) {
      $('#parseList').innerHTML = '';
      renderParseErrors([{ url: '', message: String(e.message || e) }]);
      toast('解析失败：' + (e.message || e), 'err');
    } finally {
      btn.disabled = false;
      if (spin) spin.hidden = true;
    }
  }

  function renderParseErrors(errs) {
    const box = $('#parseErrors');
    if (!errs.length) { box.hidden = true; box.innerHTML = ''; return; }
    box.hidden = false;
    box.innerHTML = errs.map((e) => `<div class="error-item"><span class="err">${esc(e.message || '解析失败')}</span>${e.url ? `<a href="${esc(e.url)}" target="_blank" rel="noreferrer">${esc(e.url.slice(0, 60))}</a>` : ''}</div>`).join('');
  }

  function renderParsed() {
    const list = $('#parseList');
    list.innerHTML = '';
    const items = state.parsed;
    $('#parseSummary').textContent = items.length ? `${items.length} 项 · 已选 ${state.selected.size}` : '没有结果';
    if (!items.length) { list.innerHTML = '<div class="empty small"><p>没有解析到内容</p></div>'; return; }

    // 按合集分组
    const groups = new Map();
    items.forEach((it, idx) => {
      const pl = (it.data && it.data.playlist) || '';
      if (!groups.has(pl)) groups.set(pl, []);
      groups.get(pl).push(idx);
    });

    groups.forEach((idxs, pl) => {
      const host = document.createElement('div');
      host.className = 'parse-group';
      if (pl) {
        const head = document.createElement('div');
        head.className = 'playlist-head';
        head.innerHTML = `${I('layers', 15)}<span>${esc(pl)}</span><span class="badge">${idxs.length}</span>`;
        const btn = document.createElement('button');
        btn.className = 'btn ghost small';
        btn.innerHTML = I('download', 14) + ' 下载本合集';
        btn.onclick = () => downloadIndices(idxs);
        head.appendChild(btn);
        host.appendChild(head);
      }
      idxs.forEach((idx) => host.appendChild(parsedCard(items[idx], idx)));
      list.appendChild(host);
    });
  }

  function autoPickQuality(d) {
    const qs = (d && d.qualities || []).filter((q) => q && q.value);
    if (!qs.length) return '';
    const mode = String(state.autoQuality || 'best');
    if (mode === 'off') return '';
    if (d.kind === 'music' || mode === 'best') return qs[0].value;
    const want = Number(mode);
    if (!want) return qs[0].value;
    const heightOf = (q) => {
      const m = /(\d{3,4})\s*P/i.exec(q.label || '');
      if (m) return Number(m[1]);
      const n = Number(String(q.value).replace(/[^\d]/g, ''));
      return n >= 144 && n <= 4320 ? n : 0;
    };
    const exact = qs.find((q) => heightOf(q) === want);
    if (exact) return exact.value;
    const lower = qs.filter((q) => heightOf(q) && heightOf(q) < want)
      .sort((a, b) => heightOf(b) - heightOf(a))[0];
    return (lower || qs[qs.length - 1]).value;
  }

  function parsedCard(it, idx) {
    const d = it.data || {};
    const card = document.createElement('div');
    card.className = 'parsed-card' + (state.selected.has(idx) ? ' selected' : '');
    card.dataset.idx = idx;

    const check = document.createElement('div');
    check.className = 'parse-check';
    const cb = document.createElement('input');
    cb.type = 'checkbox';
    cb.checked = state.selected.has(idx);
    cb.onchange = () => {
      if (cb.checked) state.selected.add(idx); else state.selected.delete(idx);
      card.classList.toggle('selected', cb.checked);
      $('#parseSummary').textContent = `${state.parsed.length} 项 · 已选 ${state.selected.size}`;
    };
    check.appendChild(cb);

    const thumb = document.createElement('img');
    thumb.className = 'thumb';
    thumb.loading = 'lazy';
    thumb.alt = '';
    if (d.thumbnail) thumb.src = '/thumb?u=' + encodeURIComponent(d.thumbnail);
    thumb.onerror = () => { thumb.style.visibility = 'hidden'; };

    const main = document.createElement('div');
    main.className = 'task-main';
    const title = document.createElement('div');
    title.className = 'task-title';
    title.title = d.title || it.url || '';
    title.textContent = d.title || it.url || '(无标题)';
    const meta = document.createElement('div');
    meta.className = 'task-meta';
    const bits = [];
    if (d.kind === 'music') bits.push('<span class="badge badge-music">♪ 音乐</span>');
    if (it.downloaded) bits.push('<span class="badge badge-downloaded">' + I('check', 12) + ' 已下载</span>');
    if (d.extractor) bits.push('<span>' + esc(d.extractor) + '</span>');
    if (d.duration) bits.push('<span class="dur">' + fmtDur(d.duration) + '</span>');
    if (d.album) bits.push('<span>' + esc(d.album) + '</span>');
    if (d.artist || d.uploader) bits.push('<span>' + esc(d.artist || d.uploader) + '</span>');
    meta.innerHTML = bits.join('');
    main.appendChild(title);
    main.appendChild(meta);
    if (d.note) {
      const note = document.createElement('div');
      note.className = 'parse-note';
      const txt = document.createElement('span');
      txt.textContent = d.note;
      note.appendChild(txt);
      const site = siteLoginFor(it.url || '');
      if (site) {
        const b = document.createElement('button');
        b.type = 'button';
        b.className = 'btn ghost small note-login';
        b.textContent = '去登录' + (LOGIN_LABEL[site] || '');
        b.onclick = (e) => { e.stopPropagation(); startLogin(site); };
        note.appendChild(b);
      }
      main.appendChild(note);
    }

    const qrow = document.createElement('div');
    qrow.className = 'quality-row';
    const sel = document.createElement('select');
    (d.qualities || [{ value: 'best', label: '最高画质' }]).forEach((q) => {
      const o = document.createElement('option');
      o.value = q.value;
      o.textContent = q.label + (q.size ? ' · ' + fmtBytes(q.size) : '') + (q.desc ? ' · ' + q.desc : '');
      sel.appendChild(o);
    });
    const dl = document.createElement('button');
    dl.className = 'btn primary small';
    dl.innerHTML = I('download', 14) + ' 下载';
    dl.onclick = () => downloadOne(idx, sel.value);

    // 自动选档：解析完就替用户选好，可随时在卡片上改
    let picked = state.qsel.has(idx) ? state.qsel.get(idx) : autoPickQuality(d);
    if (!picked) {
      const ph = document.createElement('option');
      ph.value = '';
      ph.textContent = '请选择清晰度…';
      sel.insertBefore(ph, sel.firstChild);
    }
    sel.value = picked || '';
    if (picked && !state.qsel.has(idx)) state.qsel.set(idx, picked);

    const tag = document.createElement('span');
    tag.className = 'auto-tag';
    const refreshTag = () => {
      const auto = !!state.qsel.get(idx) && !!autoPickQuality(d) && state.qsel.get(idx) === autoPickQuality(d);
      tag.textContent = auto ? '自动' : '';
      tag.style.display = auto ? '' : 'none';
    };
    sel.onchange = () => {
      state.qsel.set(idx, sel.value);
      refreshTag();
    };
    refreshTag();

    qrow.appendChild(sel);
    qrow.appendChild(tag);
    qrow.appendChild(dl);

    card.appendChild(check);
    card.appendChild(thumb);
    card.appendChild(main);
    card.appendChild(qrow);
    return card;
  }

  function qualityLabel(idx, value) {
    const qs = (state.parsed[idx]?.data?.qualities) || [];
    const hit = qs.find((q) => String(q.value) === String(value));
    return hit ? hit.label : '';
  }

  function sizeOfQuality(idx, quality) {
    const qs = (state.parsed[idx]?.data?.qualities) || [];
    const hit = qs.find((q) => String(q.value) === String(quality));
    const n = Number(hit && hit.size);
    return Number.isFinite(n) && n > 0 ? n : 0;
  }

  async function downloadOne(idx, quality) {
    const it = state.parsed[idx];
    if (!it) return;
    const d = it.data || {};
    if (!quality) { toast('请先在卡片上选择清晰度', 'warn'); return; }
    state.qsel.set(idx, quality);
    try {
      await api('/api/download', {
        method: 'POST',
        body: {
          url: it.url, quality: quality || 'best',
          quality_label: qualityLabel(idx, quality),
          title: d.title || '', thumbnail: d.thumbnail || '',
          extractor: d.extractor || '', duration: d.duration || 0,
          filesize: sizeOfQuality(idx, quality || 'best'),
        },
      });
      toast('已加入队列：' + (d.title || '').slice(0, 24), 'ok');
      it.downloaded = true;
      pollTasks(true);
    } catch (e) { toast('下载失败：' + (e.message || e), 'err'); }
  }

  function downloadIndices(list) {
    list.forEach((i) => {
      const it = state.parsed[i];
      if (!it) return;
      const q = state.qsel.get(i) || autoPickQuality(it.data || {});
      if (q) downloadOne(i, q);
    });
  }

  // ---------------------------------------------------------------- 队列（增量渲染）
  const taskEls = new Map();

  function statusMeta(s) {
    return ({
      queued: ['排队中', 'st-queued'],
      downloading: ['下载中', 'st-downloading'],
      processing: ['处理中', 'st-processing'],
      completed: ['已完成', 'st-completed'],
      error: ['失败', 'st-error'],
      canceled: ['已取消', 'st-canceled'],
      canceling: ['取消中', 'st-canceling'],
    })[s] || [s || '未知', ''];
  }

  function createTaskEl(t) {
    const card = document.createElement('div');
    card.className = 'task-card';
    card.dataset.id = t.id;

    const thumb = document.createElement('div');
    thumb.className = 'task-thumb';
    const thumbImg = document.createElement('img');
    thumbImg.loading = 'lazy';
    thumbImg.alt = '';
    if (t.thumbnail) thumbImg.src = '/thumb?u=' + encodeURIComponent(t.thumbnail);
    thumbImg.onerror = () => { thumb.style.visibility = 'hidden'; };
    thumb.appendChild(thumbImg);

    const body = document.createElement('div');
    body.className = 'task-main t-body';

    const title = document.createElement('div');
    title.className = 'task-title';

    const meta = document.createElement('div');
    meta.className = 'task-meta';

    const bar = document.createElement('div');
    bar.className = 'progress';
    const fill = document.createElement('div');
    fill.className = 'progress-fill';
    fill.style.width = '0%';
    bar.appendChild(fill);

    const stats = document.createElement('div');
    stats.className = 'task-stats';
    const sText = document.createElement('span');
    const sSpeed = document.createElement('span');
    const sEta = document.createElement('span');
    stats.appendChild(sText);
    stats.appendChild(sSpeed);
    stats.appendChild(sEta);

    const canvas = document.createElement('canvas');
    canvas.className = 'spark';
    canvas.width = 144;
    canvas.height = 40;

    body.appendChild(title);
    body.appendChild(meta);
    body.appendChild(bar);
    body.appendChild(stats);

    const actions = document.createElement('div');
    actions.className = 'task-actions';

    card.appendChild(thumb);
    card.appendChild(body);
    card.appendChild(actions);
    card.appendChild(canvas);

    taskEls.set(t.id, { card, thumb, title, meta, bar, fill, stats: sText, speed: sSpeed, eta: sEta, canvas, actions, sig: '', hist: [] });
    return card;
  }

  function updateTaskEl(t) {
    let rec = taskEls.get(t.id);
    if (!rec) return null;
    const [label, cls] = statusMeta(t.status);
    const sig = [t.status, label, t.quality, t.phase, t.filename, t.extractor].join('|');
    rec.card.dataset.status = t.status;

    if (rec.sig !== sig) {
      rec.sig = sig;
      rec.title.textContent = t.title || t.filename || t.url || '未命名';
      rec.title.title = (t.title || '') + '\n' + (t.url || '');
      const bits = [`<span class="st ${cls}">${esc(label)}</span>`];
      if (t.phase) bits.push(`<span>${esc(t.phase)}</span>`);
      if (t.quality) bits.push(`<span>${esc(t.quality)}</span>`);
      if (t.extractor) bits.push(`<span>${esc(t.extractor)}</span>`);
      if (t.filename) bits.push(`<span class="short" title="${esc(t.filename)}">${esc(t.filename.slice(0, 26))}</span>`);
      if (t.error) bits.push(`<span class="err" title="${esc(t.error)}">${esc(String(t.error).slice(0, 40))}</span>`);
      rec.meta.innerHTML = bits.join('');
      rec.card.classList.toggle('no-thumb', !t.thumbnail);
      rec.thumb.style.display = t.thumbnail ? '' : 'none';
      renderTaskActions(rec, t);
    }

    const done = Number(t.downloaded) || 0;
    const total = Number(t.total) || Number(t.filesize) || 0;
    const pct = t.status === 'completed' ? 100 : Math.min(100, Math.max(0, Number(t.progress) || 0));
    if (t.status === 'downloading' && !total) {
      rec.fill.classList.add('indeterminate');
    } else {
      rec.fill.classList.remove('indeterminate');
      rec.fill.style.width = pct + '%';
    }
    if (t.status === 'completed') {
      rec.stats.textContent = t.filesize ? fmtBytes(t.filesize) : (total ? fmtBytes(total) : '');
    } else if (total) {
      rec.stats.textContent = `${fmtBytes(done)} / ${fmtBytes(total)}`;
    } else {
      rec.stats.textContent = done ? fmtBytes(done) : '';
    }
    rec.speed.textContent = t.status === 'downloading' ? fmtSpeed(t.speed) : '';
    rec.eta.textContent = t.status === 'downloading' && t.eta ? '剩 ' + fmtEta(t.eta) : '';

    if (t.status === 'downloading') {
      const sp = Number(t.speed) || 0;
      rec.hist.push(sp);
      if (rec.hist.length > 24) rec.hist.shift();
      drawSpark(rec.canvas, rec.hist);
    }
    return rec.card;
  }

  function renderTaskActions(rec, t) {
    rec.actions.innerHTML = '';
    const add = (icon, title, fn, extra = '') => {
      const b = document.createElement('button');
      b.className = 'icon-btn ' + extra;
      b.title = title;
      b.innerHTML = I(icon, 16);
      b.onclick = fn;
      rec.actions.appendChild(b);
      return b;
    };
    if (t.status === 'downloading' || t.status === 'processing') {
      add('x', '取消', () => taskAction(t.id, 'cancel'));
    } else if (t.status === 'error' || t.status === 'canceled') {
      add('refresh-cw', '重试', () => taskAction(t.id, 'retry'));
    } else if (t.status === 'completed') {
      add('play', '打开文件', () => taskAction(t.id, 'open'));
      add('folder-open', '打开所在文件夹', () => taskAction(t.id, 'reveal'));
    }
    if (t.status === 'queued') add('arrow-up', '插队（提高优先级）', () => taskAction(t.id, 'bump'));
    add('trash-2', '从列表移除', () => taskAction(t.id, 'delete'));
  }

  async function taskAction(id, act) {
    try {
      if (act === 'delete') await api('/api/tasks/' + id, { method: 'DELETE' });
      else if (act === 'reveal') await api('/api/reveal', { method: 'POST', body: { path: (state.tasks.get(id) || {}).filepath || '' } });
      else await api('/api/tasks/' + id + '/' + act, { method: 'POST' });
      pollTasks(true);
    } catch (e) { toast('操作失败：' + (e.message || e), 'err'); }
  }

  function drawSpark(canvas, hist) {
    const ctx = canvas.getContext('2d');
    const w = canvas.width, h = canvas.height;
    ctx.clearRect(0, 0, w, h);
    if (!hist.length) return;
    const max = Math.max.apply(null, hist) || 1;
    ctx.beginPath();
    hist.forEach((v, i) => {
      const x = (i / Math.max(1, hist.length - 1)) * (w - 2) + 1;
      const y = h - 3 - (v / max) * (h - 8);
      i ? ctx.lineTo(x, y) : ctx.moveTo(x, y);
    });
    ctx.strokeStyle = getComputedStyle(document.documentElement).getPropertyValue('--accent').trim() || '#5b8def';
    ctx.lineWidth = 2;
    ctx.lineJoin = 'round';
    ctx.stroke();
  }

  function renderTaskList(list) {
    const wrap = $('#taskList');
    const empty = $('#taskEmpty');
    const ids = list.map((t) => t.id);
    state.taskOrder = ids;

    if (!list.length) {
      if (empty) empty.hidden = false;
      taskEls.forEach((rec) => rec.card.remove());
      taskEls.clear();
      $('#taskSummary').textContent = '暂无任务';
      return;
    }
    if (empty) empty.hidden = true;

    // 移除消失的卡片
    Array.from(taskEls.keys()).forEach((id) => {
      if (!ids.includes(id)) { taskEls.get(id).card.remove(); taskEls.delete(id); }
    });

    // 顺序对齐（只移动变化节点）
    let cursor = wrap.firstElementChild;
    list.forEach((t) => {
      const rec = taskEls.get(t.id) || (() => { const c = createTaskEl(t); wrap.appendChild(c); return taskEls.get(t.id); })();
      updateTaskEl(t);
      if (rec.card === cursor) { cursor = cursor.nextElementSibling; }
      else if (!cursor || rec.card.compareDocumentPosition(cursor) & Node.DOCUMENT_POSITION_FOLLOWING) {
        wrap.insertBefore(rec.card, cursor);
      }
    });

    const q = state.tasks;
    const act = list.filter((t) => t.status === 'downloading' || t.status === 'processing').length;
    const queued = list.filter((t) => t.status === 'queued').length;
    const done = list.filter((t) => t.status === 'completed').length;
    const err = list.filter((t) => t.status === 'error').length;
    $('#taskSummary').textContent = `进行中 ${act} · 排队 ${queued} · 完成 ${done}${err ? ' · 失败 ' + err : ''}`;
    const badge = $('#activeBadge');
    if (badge) { badge.hidden = !act; badge.textContent = act + ' 个进行中'; }
  }

  function renderPauseBtn() {
    const b = $('#pauseBtn');
    if (!b) return;
    b.innerHTML = (state.paused ? I('play', 15) + ' 继续排队' : I('pause', 15) + ' 暂停排队');
    b.classList.toggle('active', state.paused);
  }

  let pollTimer = null;
  async function pollTasks(force = false) {
    try {
      const d = await api('/api/tasks?limit=200');
      const list = d.tasks || [];
      state.tasks = new Map(list.map((t) => [t.id, t]));
      state.paused = !!d.stats?.paused;
      renderPauseBtn();
      renderTaskList(list);
      notifyFinished(list);
    } catch (e) { /* 静默 */ }
  }

  const notified = new Set();
  function notifyFinished(list) {
    list.forEach((t) => {
      if (t.status === 'completed' && !notified.has(t.id) && notified.size < 400) {
        notified.add(t.id);
        if (!state.config || state.config.notify === false) return;
        if (document.hidden && 'Notification' in window && Notification.permission === 'granted') {
          new Notification('下载完成', { body: t.title || t.filename || '' });
        }
      }
    });
  }

  // ---------------------------------------------------------------- 爬虫控制台
  async function loadCrawler() {
    try {
      const d = await api('/api/crawler/overview');
      state.lastCrawler = d;
      const c = d.counters || {};
      $('#crRpm') && ($('#crRpm').textContent = d.rpm || 0);
      $('#crReq') && ($('#crReq').textContent = (c.tasks_completed || 0) + (c.tasks_failed || 0));
      const reqOk = c.tasks_completed || 0, reqBad = c.tasks_failed || 0;
      const rate = reqOk + reqBad ? Math.round(reqOk * 100 / (reqOk + reqBad)) : 0;
      $('#crOk') && ($('#crOk').textContent = (reqOk + reqBad) ? rate + '%' : '—');
      $('#crAvg') && ($('#crAvg').textContent = c.avg_ms ? Math.round(c.avg_ms) + ' ms' : '—');
      $('#crDedup') && ($('#crDedup').textContent = c.dedup_hits || 0);
      $('#crMiddlewares') && ($('#crMiddlewares').textContent = '中间件：' + (d.middlewares || []).join(' → '));
      $('#crPipeline') && ($('#crPipeline').textContent = '管线：' + (d.pipeline || []).join(' → '));
      $('#crDb') && ($('#crDb').textContent = 'SQLite frontier · ' + ((d.queue && d.queue.busy) ? Object.keys(d.queue.busy).length : 0) + ' 站点活跃');
      renderSites(d.sites || []);
      renderEvents(d.events || []);
    } catch (e) { /* silent */ }
  }

  function renderSites(sites) {
    const tbody = $('#crSites tbody');
    if (!tbody) return;
    if (!sites.length) {
      tbody.innerHTML = '<tr><td colspan="7" class="cr-empty">暂无站点请求</td></tr>';
      return;
    }
    tbody.innerHTML = sites.map((s) => {
      const ok = s.ok || 0, bad = s.fail || 0;
      const rate = ok + bad ? Math.round(ok * 100 / (ok + bad)) : 0;
      const cool = s.cooldown_s > 0 ? `<span class="st st-error">${s.cooldown_s}s</span>` : '<span class="st st-completed">正常</span>';
      return `<tr>
        <td><b>${esc(s.site)}</b></td>
        <td>${esc(s.busy || 0)} / ${esc(s.limit || 2)}</td>
        <td>${esc(s.delay || 0.2)}s</td>
        <td><span class="st st-completed">${ok}</span> / <span class="st ${bad ? 'st-error' : 'st-queued'}">${bad}</span></td>
        <td>${s.avg_ms ? Math.round(s.avg_ms) : '—'}</td>
        <td>${cool}</td>
        <td><button class="btn ghost mini" data-probe="${esc(s.site)}">探测</button></td>
      </tr>`;
    }).join('');
    tbody.querySelectorAll('[data-probe]').forEach((b) => {
      b.onclick = async () => {
        b.disabled = true;
        try {
          const r = await api('/api/crawler/probe', { method: 'POST', body: { site: b.dataset.probe } });
          toast(r.ok ? `${b.dataset.probe} 可达 · ${r.ms}ms` : `${b.dataset.probe} 不可达 · ${(r.error || '').slice(0, 40)}`, r.ok ? 'ok' : 'err');
          loadCrawler();
        } catch (e) { toast('探测失败', 'err'); }
        b.disabled = false;
      };
    });
  }

  function renderEvents(events) {
    const ul = $('#crEvents');
    if (!ul) return;
    if (!events.length) { ul.innerHTML = '<li class="cr-empty">暂无事件</li>'; return; }
    ul.innerHTML = events.slice(0, 14).map((e) => {
      const t = new Date((e.ts || 0) * 1000);
      const hh = String(t.getHours()).padStart(2, '0') + ':' + String(t.getMinutes()).padStart(2, '0') + ':' + String(t.getSeconds()).padStart(2, '0');
      return `<li><span class="cr-time">${hh}</span><span class="st ${e.kind === 'error' ? 'st-error' : (e.kind === 'completed' ? 'st-completed' : 'st-queued')}">${esc(e.kind || '')}</span><span class="cr-ev-text" title="${esc(e.detail || '')}">${esc((e.detail || '').slice(0, 70))}</span></li>`;
    }).join('');
  }

  // ---------------------------------------------------------------- 历史
  async function loadHistory() {
    try {
      const d = await api('/api/history');
      state.history = d.history || [];
      renderHistoryChips();
      renderHistory();
    } catch (e) { /* ignore */ }
  }

  function renderHistoryChips() {
    const box = $('#historyChips');
    if (!box) return;
    const sites = Array.from(new Set(state.history.map((h) => h.site || '').filter(Boolean)));
    box.innerHTML = '';
    const all = document.createElement('button');
    all.className = 'fchip' + (state.siteFilter ? '' : ' active');
    all.textContent = '全部 ' + state.history.length;
    all.onclick = () => { state.siteFilter = ''; renderHistoryChips(); renderHistory(); };
    box.appendChild(all);
    sites.forEach((s) => {
      const n = state.history.filter((h) => h.site === s).length;
      const b = document.createElement('button');
      b.className = 'fchip' + (state.siteFilter === s ? ' active' : '');
      b.textContent = s + ' ' + n;
      b.onclick = () => { state.siteFilter = s; renderHistoryChips(); renderHistory(); };
      box.appendChild(b);
    });
  }

  function renderHistory() {
    const box = $('#historyList');
    if (!box) return;
    const q = state.historyQuery.trim().toLowerCase();
    let rows = state.history;
    if (state.siteFilter) rows = rows.filter((h) => h.site === state.siteFilter);
    if (q) rows = rows.filter((h) => (h.title || '').toLowerCase().includes(q) || (h.url || '').toLowerCase().includes(q));
    if (!rows.length) { box.innerHTML = '<div class="empty small" id="historyEmpty"><p>还没有下载记录</p></div>'; return; }
    box.innerHTML = rows.slice(0, 80).map((h, i) => `
      <div class="history-item" data-i="${i}">
        <span class="history-ico">${I('film', 16)}</span>
        <div class="history-main">
          <div class="history-title" title="${esc(h.title || '')}">${esc(h.title || h.filename || '(无标题)')}</div>
          <div class="history-meta"><span>${esc(h.site || '')}</span><span>${esc(h.quality || '')}</span><span>${fmtBytes(h.filesize)}</span><span>${h.finished ? new Date(h.finished * 1000).toLocaleString('zh-CN', { hour12: false }).slice(5, 16) : ''}</span></div>
        </div>
        <div class="task-actions">
          <button class="icon-btn" data-act="open" title="打开文件">${I('play', 15)}</button>
          <button class="icon-btn" data-act="reveal" title="打开所在文件夹">${I('folder-open', 15)}</button>
        </div>
      </div>`).join('');
    box.querySelectorAll('.history-item').forEach((el) => {
      const row = rows[Number(el.dataset.i)];
      el.querySelectorAll('[data-act]').forEach((b) => {
        b.onclick = async () => {
          const act = b.dataset.act;
          if (act === 'open') {
            const r = await api('/api/reveal', { method: 'POST', body: { path: row.filepath || row.filename || '' } });
            return;
          }
          await api('/api/reveal', { method: 'POST', body: { path: row.filepath || '' } });
        };
      });
    });
  }

  // ---------------------------------------------------------------- 站点目录
  let sitesCache = null;

  function renderSites(keyword) {
    const body = $('#sitesBody');
    const kw = (keyword || '').trim().toLowerCase();
    const groups = (sitesCache && sitesCache.groups) || [];
    let shown = 0;
    const html = groups.map((g) => {
      const items = g.items.filter((it) => !kw || (it[0] + ' ' + it[1] + ' ' + (it[2] || '')).toLowerCase().includes(kw));
      if (!items.length) return '';
      shown += items.length;
      return '<div class="sites-group"><h4>' + esc(g.group) + '</h4><div class="sites-grid">' +
        items.map((it) => '<div class="site-chip"><b>' + esc(it[0]) + '</b><small>' + esc(it[1]) + '</small>' +
          (it[2] ? '<span class="tag">' + esc(it[2]) + '</span>' : '') + '</div>').join('') +
        '</div></div>';
    }).join('');
    body.innerHTML = shown ? html : '<p class="muted" style="padding:20px 0">没找到匹配的站点，直接粘贴链接试试，yt-dlp 可能也支持。</p>';
    $('#sitesCount').textContent = (sitesCache ? sitesCache.count : 0) + ' 个常用站点';
    $('#sitesExtractors').textContent = String((sitesCache && (sitesCache.extractors || sitesCache.total)) || 1000);
  }

  async function openSites() {
    $('#sitesPanel').hidden = false;
    $('#sitesSearch').focus();
    if (sitesCache) { renderSites(''); return; }
    $('#sitesBody').innerHTML = '<p class="muted" style="padding:20px 0">加载中…</p>';
    try {
      sitesCache = await api('/api/sites');
      renderSites('');
    } catch (e) {
      $('#sitesBody').innerHTML = '<p class="muted" style="padding:20px 0">加载失败：' + esc(e.message) + '</p>';
    }
  }

  function closeSites() { $('#sitesPanel').hidden = true; }

  // ---------------------------------------------------------------- 工具箱
  function showDrawer(title, body, isHtml = false) {
    $('#drawerTitle').textContent = title;
    const el = $('#drawerBody');
    if (isHtml) el.innerHTML = body; else el.textContent = body || '';
    $('#drawer').hidden = false;
  }

  async function selfCheck() {
    try {
      const d = await api('/api/selfcheck');
      const rows = [
        ['版本', d.version],
        ['yt-dlp', d.yt_dlp],
        ['ffmpeg', d.ffmpeg_ok ? '已内置 · ' + d.ffmpeg : '缺失'],
        ['Edge/Chrome', d.edge_ok ? '可用' : '未找到'],
        ['aria2', d.aria2 || '未安装'],
        ['Cookie', d.cookies_ok ? '已就绪 ' + d.cookies_count + ' 条' : '未配置'],
        ['磁盘剩余', d.free_gb + ' GB'],
        ['数据目录', d.data_dir],
      ];
      showDrawer('环境自检', rows.map(([k, v]) => `${k.padEnd(10, ' ')} ${v}`).join('\n'));
      toast('自检完成', 'ok');
      $('#ytdlpVer') && ($('#ytdlpVer').textContent = d.yt_dlp);
    } catch (e) { toast('自检失败', 'err'); }
  }

  async function openDataDir() {
    try {
      const d = await api('/api/open-data-dir', { method: 'POST', body: {} });
      toast('已打开数据目录', 'ok');
      showDrawer('数据目录', [`数据目录  ${d.path}`, `程序目录  ${d.app_dir}`, '', '配置、日志、Cookie、任务库、封面缓存都在数据目录里；', '桌面只保留一个 exe，不再产生任何文件。'].join('\n'));
    } catch (e) { toast('打开失败：' + e.message, 'err'); }
  }

  async function cleanupJunk() {
    try {
      const d = await api('/api/cleanup', { method: 'POST', body: {} });
      if (!d.ok) { toast(d.error || '清理失败', 'err'); return; }
      const moved = (d.moved || []);
      if (!moved.length) {
        toast('桌面很干净，没有需要清理的残留');
      } else {
        toast('已清理 ' + moved.length + ' 项残留', 'ok');
      }
      showDrawer('清理残留', [
        `程序目录  ${d.app_dir}`,
        `数据目录  ${d.data_dir}`,
        '',
        moved.length ? '已处理：' + moved.join('、') : '没有发现历史版本留下的文件',
        d.stale_runtime ? `清理解包残留 ${d.stale_runtime} 个` : '',
      ].filter(Boolean).join('\n'));
    } catch (e) { toast('清理失败：' + e.message, 'err'); }
  }

  async function showLogs() {
    try {
      const d = await api('/api/logs?lines=400');
      showDrawer('运行日志 · ' + (d.path || ''), (d.lines || []).join('\n'));
    } catch (e) { toast('读取日志失败', 'err'); }
  }

  async function checkUpdate() {
    try {
      const up = await api('/api/update/app');
      if (up && up.has_update) {
        toast('发现新版本 v' + up.latest + '（当前 v' + up.current + '）', 'ok', {
          label: '立即更新',
          run: () => applyAppUpdate(up),
        });
      } else if (up && up.ok) {
        toast('程序已是最新 v' + up.current);
      } else if (up) {
        toast(up.error || '检查更新失败', 'err');
      }
    } catch (e) {
      toast('检查更新失败：' + (e.message || e), 'err');
    }
    try {
      const d = await api('/api/update/ytdlp');
      if (d && d.ok && d.update) {
        toast('发现新版 yt-dlp ' + d.latest + '，点此安装', 'ok', {
          label: '安装',
          run: async () => {
            const r = await api('/api/tools/ytdlp-update', { method: 'POST' });
            toast(r.ok ? '已更新到 ' + r.version + '，重启程序生效' : ('更新失败：' + (r.error || '')), r.ok ? 'ok' : 'err');
          },
        });
      }
      const st = await api('/api/status');
      $('#ytdlpVer') && ($('#ytdlpVer').textContent = st.yt_dlp);
    } catch (e) { /* 检查 yt-dlp 失败不打断主流程 */ }
  }

  async function applyAppUpdate(up) {
    toast('开始下载 v' + up.latest + (up.size ? '（' + fmtBytes(up.size) + '）' : '') + '…');
    try {
      const r = await api('/api/update/app', { method: 'POST', body: { url: up.asset_url, size: up.size } });
      if (!r.ok) { toast('更新失败：' + (r.error || ''), 'err'); return; }
    } catch (e) {
      toast('更新失败：' + (e.message || e), 'err');
      return;
    }
    let lastPct = -1;
    const tag = setInterval(async () => {
      let s = null;
      try { s = await api('/api/update/app/status'); } catch (e) { return; /* 重启中 */ }
      if (!s) return;
      if (s.state === 'error') { clearInterval(tag); toast(s.error || '更新失败', 'err'); return; }
      if (s.state === 'installing' || s.state === 'done') {
        clearInterval(tag);
        toast('下载完成，正在替换并重启…', 'ok');
        setTimeout(() => location.reload(), 4000);
        return;
      }
      if (s.state === 'downloading' && s.total) {
        const pct = Math.floor(s.progress * 100 / s.total);
        if (pct >= lastPct + 10) {
          lastPct = pct;
          toast('下载更新 ' + pct + '%' + (s.source ? '（' + s.source + '）' : ''));
        }
      }
    }, 1500);
  }

  async function refreshAria2() {
    try {
      const d = await api('/api/tools/aria2');
      state.aria2 = d;
      const hint = $('#aria2Hint');
      if (hint) {
        if (d.installed) {
          const parts = String(d.path || '').split(/[\\/]/).filter(Boolean);
          const shortPath = parts.length > 2 ? '…\\' + parts.slice(-2).join('\\') : String(d.path || '');
          hint.innerHTML = '<span class="aria2-badge">✓ aria2 ' + (d.version || '?') +
            '</span> <span style="opacity:.65">' + (d.enabled ? '已启用' : '未启用') +
            ' · ' + shortPath + '</span>';
          hint.title = d.path || '';
        } else {
          hint.innerHTML = '<span class="aria2-badge off">未检测到 aria2 —— 点左侧按钮自动下载（约 6 MB）</span>';
        }
      }
      const en = $('#aria2Enabled');
      if (en && typeof d.enabled === 'boolean' && !state.config) en.checked = d.enabled;
    } catch (e) { /* 忽略 */ }
  }

  async function installAria2() {
    const btn = $('#aria2Btn');
    const old = btn.innerHTML;
    btn.disabled = true;
    btn.textContent = '下载中…';
    try {
      const d = await api('/api/tools/aria2', { method: 'POST', body: { action: 'install' } });
      if (d.ok) {
        toast('aria2 已就绪：' + (d.version || ''), 'ok');
        $('#aria2Enabled') && ($('#aria2Enabled').checked = true);
        await saveConfig(true).catch(() => {});
      } else {
        toast('安装失败：' + (d.error || ''), 'err');
      }
      await refreshAria2();
    } catch (e) { toast('安装失败：' + e.message, 'err'); }
    btn.disabled = false;
    btn.innerHTML = old;
  }

  async function openAria2Conf() {
    try {
      const d = await api('/api/tools/aria2', { method: 'POST', body: { action: 'conf' } });
      showDrawer('aria2 配置', [
        '配置文件  ' + d.path,
        '',
        '改完保存即可，下次下载生效；界面上改动连接数/分片会重新生成这个文件。',
        '常用参数：max-connection-per-server、split、min-split-size、max-overall-download-limit。',
      ].join('\n'));
    } catch (e) { toast('打开失败：' + e.message, 'err'); }
  }

  
// ---------------------------------------------------------------- 登录入口
function siteLoginFor(url) {
  const u = String(url || '').toLowerCase();
  if (u.includes('music.163.com') || u.includes('163cn.tv') || u.includes('126.net')) return 'netease';
  if (u.includes('y.qq.com') || u.includes('qq.com')) return 'qqmusic';
  if (u.includes('bilibili.com') || u.includes('b23.tv')) return 'bilibili';
  if (u.includes('douyin.com') || u.includes('iesdouyin.com')) return 'douyin';
  return '';
}

function openLoginPanel() {
  const row = document.querySelector('.login-row');
  if (row) {
    row.scrollIntoView({ behavior: 'smooth', block: 'center' });
    row.classList.add('flash');
    setTimeout(() => row.classList.remove('flash'), 1800);
  }
  const st = $('#loginStatus');
  if (st) st.textContent = '选一个站点登录，登录成功后自动写入 cookies.txt';
  const panel = document.getElementById('loginPanel');
  if (panel) panel.scrollIntoView({ behavior: 'smooth', block: 'nearest' });
}

// ---------------------------------------------------------------- 登录
  let loginTimer = null;
  const LOGIN_LABEL = { douyin: '抖音', netease: '网易云', qqmusic: 'QQ音乐', bilibili: 'B站' };
  async function startLogin(site) {
    site = site || 'douyin';
    const label = LOGIN_LABEL[site] || site;
    const btns = ['#loginDouyinBtn', '#loginNeteaseBtn', '#loginQQMusicBtn', '#loginBiliBtn']
      .map((s) => $(s)).filter(Boolean);
    btns.forEach((b) => { b.disabled = true; });
    const st = $('#loginStatus');
    st.textContent = '正在打开' + label + '登录窗口，扫码后自动保存…';
    try {
      await api('/api/login/' + site, { method: 'POST' });
    const cancelBtn = $('#loginCancelBtn');
    if (cancelBtn) cancelBtn.hidden = false;
      if (loginTimer) clearInterval(loginTimer);
      loginTimer = setInterval(async () => {
        try {
          const d = await api('/api/login/status');
          st.textContent = d.message || d.state;
          if (d.state === 'ok') {
            clearInterval(loginTimer); loginTimer = null; btns.forEach((b) => { b.disabled = false; });
        if ($('#loginCancelBtn')) $('#loginCancelBtn').hidden = true;
            st.textContent = '✓ ' + d.message + '，可以解析' + label + '了';
            toast(label + '登录成功', 'ok');
            loadStatus();
          } else if (d.state === 'error') {
            clearInterval(loginTimer); loginTimer = null; btns.forEach((b) => { b.disabled = false; });
        if ($('#loginCancelBtn')) $('#loginCancelBtn').hidden = true;
            st.textContent = '登录失败：' + d.message;
          }
        } catch (e) { /* ignore */ }
      }, 1500);
    } catch (e) {
      st.textContent = '登录启动失败：' + (e.message || e);
      btns.forEach((b) => { b.disabled = false; });
    }
  }

  // ---------------------------------------------------------------- 剪贴板
  async function watchClipboard() {
    if (!state.watching) return;
    try {
      const d = await api('/api/clipboard');
      const urls = d.urls || [];
      if (!urls.length) return;
      const key = urls.join('|');
      if (key === state.lastClip) return;
      state.lastClip = key;
      if (state.config && state.config.auto_parse) {
        $('#urlInput').value = urls.join('\n');
        toast('检测到剪贴板链接，已自动解析', 'ok');
        doParse();
      } else {
        toast('剪贴板里有 ' + urls.length + ' 条链接', '', {
          label: '解析', run: () => { $('#urlInput').value = urls.join('\n'); doParse(); },
        });
      }
    } catch (e) { /* ignore */ }
  }

  // ---------------------------------------------------------------- 命令面板
  const COMMANDS = [
    { title: '解析剪贴板中的链接', run: () => { $('#urlInput').focus(); doParse(); } },
    { title: '解析输入框内容', run: () => doParse() },
    { title: '暂停 / 继续排队', run: () => togglePause() },
    { title: '重试所有失败任务', run: () => retryAll() },
    { title: '清理已完成任务', run: () => clearFinished() },
    { title: '切换主题', run: () => cycleTheme() },
    { title: '环境自检', run: () => selfCheck() },
    { title: '查看运行日志', run: () => showLogs() },
    { title: '检查更新（程序 / yt-dlp）', run: () => checkUpdate() },
    { title: '打开下载目录', run: () => api('/api/open-folder', { method: 'POST', body: {} }) },
    { title: '刷新爬虫控制台', run: () => loadCrawler() },
    { title: '导出下载历史 CSV', run: () => { location.href = '/api/history/export?format=csv'; } },
    { title: '登录抖音', run: () => startLogin() },
  ];

  function openPalette() {
    $('#palette').hidden = false;
    $('#paletteInput').value = '';
    state.paletteIndex = 0;
    renderPalette('');
    setTimeout(() => $('#paletteInput').focus(), 20);
  }
  function closePalette() { $('#palette').hidden = true; }
  function renderPalette(q) {
    const list = $('#paletteList');
    const items = COMMANDS.filter((c) => c.title.toLowerCase().includes(q.toLowerCase()));
    state.paletteItems = items;
    list.innerHTML = items.map((c, i) => `<div class="palette-item ${i === state.paletteIndex ? 'active' : ''}" data-i="${i}"><span>${esc(c.title)}</span><span class="palette-kbd">↵</span></div>`).join('') || '<div class="palette-item">没有匹配的命令</div>';
    list.querySelectorAll('[data-i]').forEach((el) => {
      el.onclick = () => { const c = items[Number(el.dataset.i)]; closePalette(); c && c.run(); };
    });
  }
  function paletteKey(e) {
    const items = state.paletteItems || [];
    if (e.key === 'Escape') { closePalette(); return; }
    if (e.key === 'ArrowDown') { state.paletteIndex = Math.min(items.length - 1, state.paletteIndex + 1); renderPalette($('#paletteInput').value); e.preventDefault(); }
    if (e.key === 'ArrowUp') { state.paletteIndex = Math.max(0, state.paletteIndex - 1); renderPalette($('#paletteInput').value); e.preventDefault(); }
    if (e.key === 'Enter') {
      const c = items[state.paletteIndex];
      closePalette();
      c && c.run();
    }
  }

  // ---------------------------------------------------------------- 队列操作
  async function togglePause() {
    const url = state.paused ? '/api/queue/resume' : '/api/queue/pause';
    await api(url, { method: 'POST' });
    state.paused = !state.paused;
    renderPauseBtn();
    toast(state.paused ? '已暂停：不再领取新任务' : '已恢复排队');
    pollTasks(true);
  }
  async function retryAll() {
    const d = await api('/api/tasks/retry-all', { method: 'POST' });
    toast(d.count ? `已重新排队 ${d.count} 个任务` : '没有失败的任务');
    pollTasks(true);
  }
  async function clearFinished() {
    const d = await api('/api/tasks/clear-finished', { method: 'POST' });
    toast(d.count ? `已清理 ${d.count} 个任务` : '没有可清理的任务');
    pollTasks(true);
  }

  // ---------------------------------------------------------------- 绑定
  function bindEvents() {
    $('#themeBtn').onclick = cycleTheme;
    $('#paletteBtn').onclick = openPalette;
    $('#toolsBtn').onclick = () => $('#toolsPanel').scrollIntoView({ behavior: 'smooth', block: 'center' });
    const sitesBtn = $('#sitesBtn');
    if (sitesBtn) sitesBtn.onclick = openSites;
    $('#sitesClose').onclick = closeSites;
    $('#sitesPanel').onclick = (e) => { if (e.target.id === 'sitesPanel') closeSites(); };
    $('#sitesSearch').oninput = (e) => renderSites(e.target.value);
    const cancelLogin = $('#loginCancelBtn');
    if (cancelLogin) cancelLogin.onclick = async () => {
      try { const r = await api('/api/login/cancel', { method: 'POST' });
        if (loginTimer) { clearInterval(loginTimer); loginTimer = null; }
        cancelLogin.hidden = true;
        $('#loginStatus').textContent = '已取消登录';
        toast(r.killed ? '已关闭 ' + r.killed + ' 个登录窗口' : '已取消登录');
      } catch (e) { toast('取消失败：' + (e.message || e), 'err'); }
    };
    const loginTop = $('#loginTopBtn');
    if (loginTop) loginTop.onclick = openLoginPanel;
    $('#parseBtn').onclick = doParse;
    $('#clearParseBtn').onclick = () => { state.parsed = []; state.selected.clear(); $('#parseSection').hidden = true; };
    $('#selectAll').onchange = (e) => {
      state.selected = e.target.checked ? new Set(state.parsed.map((_, i) => i)) : new Set();
      renderParsed();
    };
    $('#downloadAllBtn').onclick = () => downloadIndices(state.parsed.map((_, i) => i));
    $('#downloadSelectedBtn').onclick = () => {
      if (!state.selected.size) { toast('先勾选要下载的视频', 'err'); return; }
      downloadIndices(Array.from(state.selected));
    };
    $('#pauseBtn').onclick = togglePause;
    $('#retryAllBtn').onclick = retryAll;
    $('#clearFinishedBtn').onclick = clearFinished;
    $('#crawlerRefreshBtn').onclick = loadCrawler;
    $('#crawlerThrottle').onchange = (e) => {
      api('/api/config', { method: 'POST', body: { autothrottle: e.target.checked } }).then(() => {
        toast(e.target.checked ? '已开启自适应限速' : '已关闭自适应限速');
      });
    };
    $('#saveConfigBtn').onclick = () => saveConfig(false).catch((e) => toast('保存失败：' + e.message, 'err'));
    $('#saveCookieBtn').onclick = () => saveConfig(false).catch(() => {});
    $('#openDirBtn').onclick = () => api('/api/open-folder', { method: 'POST', body: {} });
    $('#aria2Btn').onclick = installAria2;
    $('#aria2ConfBtn') && ($('#aria2ConfBtn').onclick = openAria2Conf);
    refreshAria2();
    $('#selfCheckBtn').onclick = selfCheck;
    $('#logsBtn').onclick = showLogs;
    $('#updateBtn').onclick = checkUpdate;
    $('#dataDirBtn').onclick = openDataDir;
    $('#cleanupBtn').onclick = cleanupJunk;
    $('#loginDouyinBtn').onclick = () => startLogin('douyin');
    const lb = $('#loginNeteaseBtn'); if (lb) lb.onclick = () => startLogin('netease');
    const lq = $('#loginQQMusicBtn'); if (lq) lq.onclick = () => startLogin('qqmusic');
    const lv = $('#loginBiliBtn'); if (lv) lv.onclick = () => startLogin('bilibili');
    $('#drawerClose').onclick = () => { $('#drawer').hidden = true; };
    $('#historySearch').oninput = (e) => { state.historyQuery = e.target.value; renderHistory(); };
    $('#exportHistoryBtn').onclick = () => { location.href = '/api/history/export?format=csv'; };
    $('#clearHistoryBtn').onclick = async () => {
      await api('/api/history', { method: 'DELETE' });
      loadHistory(); toast('历史已清空');
    };
    $('#importBtn').onclick = () => $('#fileInput').click();
    $('#fileInput').onchange = async (e) => {
      const f = e.target.files[0];
      if (!f) return;
      const text = await f.text();
      $('#urlInput').value = (($('#urlInput').value || '') + '\n' + text).trim();
      toast('已导入 ' + f.name);
    };
    $('#pasteBtn').onclick = async () => {
      try {
        const t = await navigator.clipboard.readText();
        $('#urlInput').value = (($('#urlInput').value || '') + '\n' + t).trim();
      } catch (e) { toast('浏览器不允许读剪贴板', 'err'); }
    };
    $('#clipboardWatch').onchange = (e) => {
      state.watching = e.target.checked;
      api('/api/config', { method: 'POST', body: { clipboard_watch: e.target.checked } }).catch(() => {});
    };
    $('#urlInput').addEventListener('keydown', (e) => {
      if ((e.ctrlKey || e.metaKey) && e.key === 'Enter') { e.preventDefault(); doParse(); }
    });
    $('#paletteInput').addEventListener('keydown', paletteKey);
    $('#paletteInput').addEventListener('input', (e) => { state.paletteIndex = 0; renderPalette(e.target.value); });
    $('#palette').addEventListener('click', (e) => { if (e.target.id === 'palette') closePalette(); });
    document.addEventListener('keydown', (e) => {
      if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === 'k') { e.preventDefault(); openPalette(); }
      if (e.key === '/' && document.activeElement.tagName !== 'INPUT' && document.activeElement.tagName !== 'TEXTAREA') {
        e.preventDefault(); $('#urlInput').focus();
      }
    });
    ['concurrent', 'fragments', 'speedLimit', 'maxRetries', 'domainLimit'].forEach((id) => {
      const el = $('#' + id);
      if (!el) return;
      el.oninput = () => {
        const v = Number(el.value);
        const map = { concurrent: 'concurrentVal', fragments: 'fragmentsVal', maxRetries: 'maxRetriesVal', domainLimit: 'domainLimitVal', aria2Conn: 'aria2ConnVal', aria2Split: 'aria2SplitVal' };
        if (map[id]) $('#' + map[id]).textContent = v;
        if (id === 'speedLimit') $('#speedLimitVal').textContent = v ? v + ' MB/s' : '不限';
      };
    });

    // 拖拽导入
    const comp = $('#composer');
    ['dragenter', 'dragover'].forEach((ev) => comp.addEventListener(ev, (e) => {
      e.preventDefault(); comp.classList.add('dragover');
    }));
    ['dragleave', 'drop'].forEach((ev) => comp.addEventListener(ev, (e) => {
      e.preventDefault(); comp.classList.remove('dragover');
    }));
    comp.addEventListener('drop', async (e) => {
      const f = e.dataTransfer.files[0];
      if (!f) return;
      const text = await f.text();
      $('#urlInput').value = text.trim();
      if (state.config && state.config.auto_parse) doParse();
    });
  }

  // ---------------------------------------------------------------- 启动
  async function init() {
    applyTheme(localStorage.getItem('vg-theme') || 'dark');
    hydrateIcons();
    bindEvents();
    try { await loadStatus(); } catch (e) { toast('无法连接本地服务', 'err'); }
    loadStats();
    loadHistory();
    pollTasks();
    loadCrawler();
    pollTimer = setInterval(pollTasks, 900);
    setInterval(loadStats, 15000);
    setInterval(loadCrawler, 3000);
    setInterval(loadHistory, 20000);
    setInterval(watchClipboard, 2500);
    if ('Notification' in window && Notification.permission === 'default') {
      setTimeout(() => Notification.requestPermission().catch(() => {}), 4000);
    }
  }

  document.addEventListener('DOMContentLoaded', init);
})();
