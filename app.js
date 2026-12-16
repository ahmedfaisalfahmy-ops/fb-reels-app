const $ = (s) => document.querySelector(s);
let state = { jobs: [] };
let pollTimer = null;

async function api(path, opts = {}) {
  const res = await fetch(path, {
    credentials: 'same-origin',
    headers: { 'Content-Type': 'application/json' },
    ...opts,
  });
  if (res.status === 401) { showGate(); throw new Error('unauth'); }
  const data = await res.json().catch(() => ({}));
  if (!res.ok) throw new Error(data.error || data.note || ('HTTP ' + res.status));
  return data;
}

function showGate() { $('#gate').classList.remove('hidden'); }

$('#gate-form').addEventListener('submit', async (e) => {
  e.preventDefault();
  $('#gate-err').textContent = '';
  try {
    await api('/api/login', { method: 'POST', body: JSON.stringify({ code: $('#gate-code').value.trim() }) });
    $('#gate').classList.add('hidden');
    boot();
  } catch (err) {
    $('#gate-err').textContent = 'الكود غلط';
  }
});

function fmtDur(s) {
  if (!s) return '';
  s = Math.round(s);
  const m = Math.floor(s / 60), r = s % 60;
  return m + ':' + String(r).padStart(2, '0');
}
function fmtSize(b) {
  if (!b) return '';
  const mb = b / (1024 * 1024);
  return mb >= 1024 ? (mb / 1024).toFixed(1) + ' جيجا' : mb.toFixed(1) + ' ميجا';
}
function esc(t) { return (t || '').replace(/[&<>"]/g, c => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;' }[c])); }

/* ---------------- lock screen + background audio ---------------- */
const MS = ('mediaSession' in navigator) ? navigator.mediaSession : null;
let nowPlaying = null;
let mediaHandlersOn = false;

function thumbSrc(job) {
  const u = job.thumb_url || job.thumb || ('/t/' + job.id);
  if (!u) return '';
  if (!job.thumb_v || u.indexOf('data:') === 0) return u;
  return u + (u.indexOf('?') >= 0 ? '&' : '?') + 'v=' + job.thumb_v;
}

function thumbOf(job) { return thumbSrc(job); }

function pushPosition() {
  if (!MS || !MS.setPositionState || !nowPlaying) return;
  const v = nowPlaying.el || nowPlaying.video;
  if (!v || !isFinite(v.duration) || v.duration <= 0) return;
  try {
    MS.setPositionState({
      duration: v.duration,
      playbackRate: v.playbackRate || 1,
      position: Math.min(Math.max(v.currentTime, 0), v.duration),
    });
  } catch (e) { /* some browsers refuse odd values */ }
}

function syncPlaybackState() {
  if (!MS) return;
  const el = nowPlaying && (nowPlaying.el || nowPlaying.video);
  try { MS.playbackState = el && !el.paused ? 'playing' : 'paused'; } catch (e) { /* ignore */ }
}

function setNowPlaying(video, job, container, mediaEl) {
  nowPlaying = { video, el: mediaEl || video, job, container: container || null };
  if (MS) {
    try {
      MS.metadata = new MediaMetadata({
        title: job.title || 'ريل',
        artist: job.author || 'ريلز',
        album: job.category || 'ريلز',
        artwork: [{ src: thumbOf(job), sizes: '640x360', type: 'image/jpeg' }],
      });
    } catch (e) { /* ignore */ }
  }
  pushPosition();
  syncPlaybackState();
}

function clearNowPlaying() {
  nowPlaying = null;
  if (!MS) return;
  try { MS.metadata = null; MS.playbackState = 'none'; } catch (e) { /* ignore */ }
}

function seekBy(delta) {
  const v = nowPlaying && (nowPlaying.el || nowPlaying.video);
  if (!v) return;
  const end = isFinite(v.duration) ? v.duration : v.currentTime + Math.abs(delta);
  v.currentTime = Math.min(Math.max(0, v.currentTime + delta), end);
  pushPosition();
}

function stepSlide(delta) {
  if (!nowPlaying || !nowPlaying.container) return;
  const { container, video } = nowPlaying;
  const slides = Array.from(container.querySelectorAll('.slide'));
  const at = slides.findIndex(s => s.contains(video));
  if (at < 0) return;
  const target = slides[at + delta];
  if (!target) return;
  const v = target.querySelector('video');
  if (!v) return;
  const wasListen = listenOn;
  video.pause();
  stopListen();
  // claim the next slide right away, so a second press of the button does not land on the old one
  setNowPlaying(v, target._job || nowPlaying.job, container);
  try { target.scrollIntoView({ block: 'start', behavior: 'auto' }); } catch (e) { container.scrollTop = target.offsetTop; }
  if (wasListen) { startListen(target); return; }
  v.muted = false;
  v.play().catch(() => { v.muted = true; v.play().catch(() => {}); });
}

/* ---------------- our own listen mode: audio keeps playing with the screen off ---------------- */
let listenEl = null;
let listenOn = false;
let listenSlide = null;

function ensureListenEl() {
  if (!listenEl) {
    listenEl = document.createElement('audio');
    listenEl.preload = 'auto';
    listenEl.setAttribute('playsinline', '');
    listenEl.style.display = 'none';
    document.body.appendChild(listenEl);
    listenEl.addEventListener('timeupdate', pushPosition);
    listenEl.addEventListener('playing', syncPlaybackState);
    listenEl.addEventListener('pause', syncPlaybackState);
  }
  return listenEl;
}

function listenButtons(slide, on) {
  const b = slide.querySelector('.listen-btn');
  if (!b) return;
  b.textContent = on ? 'فيديو' : 'استمع';
  b.setAttribute('aria-pressed', on ? 'true' : 'false');
  b.title = on ? 'رجّع الفيديو' : 'اسمع الريل والصوت شغال والشاشة مقفولة';
  slide.classList.toggle('listening', !!on);
}

function stopListen() {
  if (listenEl) {
    try { listenEl.pause(); } catch (e) { /* ignore */ }
    listenEl.removeAttribute('src');
    try { listenEl.load(); } catch (e) { /* ignore */ }
  }
  if (listenSlide) listenButtons(listenSlide, false);
  listenOn = false;
  listenSlide = null;
}

function startListen(slide) {
  const video = slide.querySelector('video');
  const job = slide._job;
  if (!video || !job) return;
  if (listenOn && listenSlide === slide) return;
  stopListen();
  const el = ensureListenEl();
  const at = video.currentTime || 0;
  const direct = video.getAttribute('src') || ('/f/' + job.id);
  const proxy = video.dataset.proxy || ('/f/' + job.id);
  el.onerror = () => {
    // the stored file may be refused by the media element (content type), so stream it from our own server
    if (el.getAttribute('src') !== proxy) {
      el.setAttribute('src', proxy);
      el.addEventListener('loadedmetadata', () => { try { el.currentTime = at; } catch (e) { /* ignore */ } }, { once: true });
      el.play().catch(() => { stopListen(); setStatus('مش قادر أشغّل الصوت للريل ده.', 'err'); });
    } else {
      stopListen();
      setStatus('مش قادر أشغّل الصوت للريل ده.', 'err');
    }
  };
  el.addEventListener('loadedmetadata', () => { try { el.currentTime = at; } catch (e) { /* ignore */ } }, { once: true });
  el.src = direct;
  video.muted = true;
  video.pause();
  listenOn = true;
  listenSlide = slide;
  listenButtons(slide, true);
  setNowPlaying(video, job, slide.parentNode, el);
  el.play().then(() => {
    setNowPlaying(video, job, slide.parentNode, el);
    setStatus('الصوت شغال. اقفل الشاشة أو اطلع من التطبيق والصوت هيفضل ماشي.', 'ok');
  }).catch(() => {
    stopListen();
    setStatus('مش قادر أشغّل الصوت للريل ده.', 'err');
  });
}

function backToVideo(slide) {
  const el = listenEl;
  const at = el ? el.currentTime : 0;
  stopListen();
  const video = slide.querySelector('video');
  if (!video) return;
  video.muted = false;
  if (isFinite(at) && at > 0) { try { video.currentTime = at; } catch (e) { /* ignore */ } }
  video.play().catch(() => {});
  setNowPlaying(video, slide._job, slide.parentNode, video);
}

function installMediaHandlers() {
  if (!MS || mediaHandlersOn) return;
  mediaHandlersOn = true;
  const on = (action, fn) => { try { MS.setActionHandler(action, fn); } catch (e) { /* unsupported action */ } };
  on('play', () => { if (nowPlaying) (nowPlaying.el || nowPlaying.video).play().catch(() => {}); });
  on('pause', () => { if (nowPlaying) (nowPlaying.el || nowPlaying.video).pause(); });
  on('stop', () => { if (nowPlaying) (nowPlaying.el || nowPlaying.video).pause(); });
  on('seekbackward', (d) => seekBy(-((d && d.seekOffset) || 10)));
  on('seekforward', (d) => seekBy((d && d.seekOffset) || 10));
  on('seekto', (d) => {
    const v = nowPlaying && (nowPlaying.el || nowPlaying.video);
    if (v && d && d.seekTime != null) { v.currentTime = d.seekTime; pushPosition(); }
  });
  on('nexttrack', () => stepSlide(1));
  on('previoustrack', () => stepSlide(-1));
}
installMediaHandlers();

// never tear playback down just because the page went to the background
document.addEventListener('visibilitychange', () => {
  if (document.hidden) return;
  document.querySelectorAll('video').forEach(v => {
    if (!v.paused && (!nowPlaying || v !== nowPlaying.video)) v.pause();
  });
});

function setStatus(msg, kind) {
  const el = $('#status');
  el.textContent = msg || '';
  el.className = 'status' + (kind ? ' ' + kind : '');
}

function card(item) {
  const el = document.createElement('article');
  el.className = 'card';
  el.innerHTML = `
    <div class="poster">
      ${item.thumb ? `<img src="${esc(item.thumb)}" alt="" loading="lazy">` : ''}
      <div class="play"><span>▶</span></div>
      ${item.duration ? `<span class="dur">${fmtDur(item.duration)}</span>` : ''}
    </div>
    <div class="card-body">
      <div class="card-title">${esc(item.title || 'ريل')}</div>
      <div class="card-meta">${esc(item.author || '')}</div>
      <div class="card-actions">
        <button class="dl icon-btn" type="button" title="تحميل" aria-label="تحميل">⤓</button>
      </div>
    </div>`;
  el.querySelector('.dl').addEventListener('click', async (e) => {
    const btn = e.currentTarget;
    btn.disabled = true; btn.textContent = 'اتضاف';
    try {
      await api('/api/jobs', { method: 'POST', body: JSON.stringify({ items: [item] }) });
      await refreshJobs();
    } catch (err) { btn.textContent = 'تحميل'; btn.disabled = false; setStatus('مش قادر أضيف التحميل: ' + err.message, 'err'); }
  });
  const poster = el.querySelector('.poster');
  poster.addEventListener('click', async () => {
    const vid = poster.querySelector('video');
    if (vid) { if (vid.paused) vid.play(); else vid.pause(); return; }
    poster.classList.add('skeleton');
    try {
      const r = await api('/api/preview?url=' + encodeURIComponent(item.webpage_url || item.url));
      poster.classList.remove('skeleton');
      poster.innerHTML = `<video src="${esc(r.url)}" playsinline></video>`;
      const v = poster.querySelector('video');
      v.play();
      v.addEventListener('click', (ev) => { ev.stopPropagation(); if (v.paused) v.play(); else v.pause(); });
    } catch (err) {
      poster.classList.remove('skeleton');
      setStatus('المعاينة مش متاحة للريل ده، بس التحميل شغال.', 'err');
    }
  });
  return el;
}

function renderItems(items) {
  const grid = $('#grid');
  grid.innerHTML = '';
  items.forEach(it => grid.appendChild(card(it)));
}

$('#search-form').addEventListener('submit', async (e) => {
  e.preventDefault();
  const raw = $('#url').value.trim();
  if (!raw) return;
  const btn = $('#go');
  btn.disabled = true; btn.textContent = 'بيدوّر…';
  setStatus('بقرأ الرابط…');
  $('#grid').innerHTML = '';
  try {
    const r = await api('/api/resolve', { method: 'POST', body: JSON.stringify({ url: raw }) });
    if (r.status === 'ok' && r.items && r.items.length) {
      renderItems(r.items);
      setStatus(r.items.length + ' ريل', 'ok');
    } else {
      const ar = {
        link_only: 'ده لينك صفحة. افتح الفيديو على فيسبوك، Share ← Copy link، والصق اللينك هنا.',
        unsupported: 'ده مش لينك فيسبوك.',
        error: 'مش قادر أقرأ اللينك ده. اتأكد إنه فيديو عام وشغال.'
      };
      setStatus(ar[r.status] || r.note || 'مفيش نتايج', 'err');
    }
  } catch (err) {
    setStatus('حصلت مشكلة: ' + err.message, 'err');
  } finally {
    btn.disabled = false; btn.textContent = 'هات الريلز';
  }
});

function chip(status) {
  const map = {
    queued: ['في الطابور', 'active'], downloading: ['بينزل', 'active'],
    done: ['جاهز', 'done'], error: ['فشل', 'error'], expired: ['اتمسح', ''],
    skipped: ['اتخطى', '']
  };
  const [label, cls] = map[status] || [status, ''];
  return `<span class="chip ${cls}">${label}</span>`;
}

function jobRow(job) {
  const el = document.createElement('div');
  el.className = 'job';
  const pct = job.status === 'done' ? 100 : (job.progress || 0);
  el.innerHTML = `
    <img class="job-thumb" src="${esc(job.thumb || '')}" alt="" onerror="this.style.visibility='hidden'">
    <div class="job-main">
      <div class="job-title">${esc(job.title || job.url)}</div>
      <div class="bar"><i style="width:${pct}%"></i></div>
      <div class="job-sub">
        ${chip(job.status)}
        <span>${job.status === 'done' ? fmtSize(job.bytes) : (job.progress ? job.progress.toFixed(1) + '%' : '')}</span>
        ${job.speed ? `<span>${esc(job.speed)}</span>` : ''}
        ${job.eta ? `<span>باقي ${esc(job.eta)}</span>` : ''}
        ${job.error ? `<span class="err">${esc(job.error).slice(0, 120)}</span>` : ''}
      </div>
    </div>
    <div class="job-actions">
      ${job.status === 'done' ? `<a class="dl" href="/d/${job.id}" download>حفظ</a>` : ''}
      <button class="ghost del" type="button">حذف</button>
    </div>`;
  el.querySelector('.del').addEventListener('click', async () => {
    await api('/api/jobs/' + job.id, { method: 'DELETE' });
    refreshJobs();
  });
  return el;
}

function srcOf(job) {
  const s = (job.source || '').trim().toLowerCase();
  if (s && s !== 'link') return 'feed';          // feed, search, or any future collector source
  if (s === 'link') return 'link';
  return job.category === 'من الفيد' ? 'feed' : 'link';
}
function srcLabel(job) {
  const s = (job.source || '').trim().toLowerCase();
  if (s === 'search') return 'من البحث';
  if (s === 'feed' || s === 'من الفيد') return 'من الفيد';
  return '';
}

function renderJobs() {
  const wrap = $('#queue-wrap');
  const list = $('#queue');
  const jobs = (state.jobs || []).filter(j => srcOf(j) === 'link');
  if (!jobs.length) { wrap.classList.add('hidden'); return; }
  wrap.classList.remove('hidden');
  list.innerHTML = '';
  jobs.forEach(j => list.appendChild(jobRow(j)));
  const anyDone = (state.jobs || []).some(j => srcOf(j) === 'link' && j.status === 'done');
  $('#zip').classList.toggle('hidden', !anyDone);
  const busy = jobs.some(j => j.status === 'queued' || j.status === 'downloading');
  if (busy && !pollTimer) pollTimer = setInterval(refreshJobs, 2000);
  if (!busy && pollTimer) { clearInterval(pollTimer); pollTimer = null; }
}

async function refreshJobs() {
  try {
    const r = await api('/api/jobs');
    state.jobs = r.jobs || [];
    renderJobs();
    renderLibrary();
    const pending = (state.jobs || []).some(j => j.status === 'queued' || j.status === 'downloading');
    if (pending && !pollTimer) pollTimer = setInterval(refreshJobs, 3000);
    if (!pending && pollTimer) { clearInterval(pollTimer); pollTimer = null; }
  } catch (err) { /* ignore transient */ }
}

$('#clear').addEventListener('click', async () => {
  await api('/api/jobs/clear', { method: 'POST', body: '{}' });
  refreshJobs();
});

async function boot() {
  try {
    const s = await api('/api/state');
    state = s;
    state.categories = s.categories || [];
    state.drive = s.drive || { connected: false, ready: false };
    const dc = $('#drive-connect');
    if (dc) {
      const ready = !!(state.drive && state.drive.ready);
      const on = !!(state.drive && state.drive.connected);
      dc.classList.toggle('hidden', !ready);
      dc.textContent = on ? 'درايف متصل ✓' : 'اربط درايف';
      dc.classList.toggle('drive-on', on);
    }
    if (s.config && s.config.keep_hours) $('#keep').textContent = s.config.keep_hours;
    renderJobs();
    renderLibrary();
  } catch (err) {
    if (err.message !== 'unauth') showGate();
  }
}
boot();

/* ---------------- tabs + library + categories ---------------- */
let activeTab = 'add';
let activeCat = '__all__';
let activeLang = '__all__';

function langGroup(job) {
  const v = (job && job.language || '').toLowerCase();
  if (!v) return '';
  return v.indexOf('ar') === 0 ? 'ar' : 'other';
}
function arabicFirst(list) {
  return list.filter(j => langGroup(j) === 'ar').concat(list.filter(j => langGroup(j) !== 'ar'));
}

function pushLayer(kind) {
  try { history.pushState({ reelsLayer: kind }, ''); } catch (e) { /* ignore */ }
}

function popLayer(kind) {
  if (history.state && history.state.reelsLayer === kind) { history.back(); return true; }
  return false;
}

window.addEventListener('popstate', () => {
  const player = $('#player');
  if (player && !player.classList.contains('hidden')) {
    closePlayer();
    return;
  }
  if (document.body.classList.contains('feed-mode')) {
    setTab(feedBackTo || 'add', true);
  }
});

function setTab(name, fromHistory) {
  const prev = activeTab;
  activeTab = name;
  $('#tab-add').classList.toggle('active', name === 'add');
  $('#tab-lib').classList.toggle('active', name === 'lib');
  $('#view-add').classList.toggle('hidden', name !== 'add');
  $('#view-lib').classList.toggle('hidden', name !== 'lib');
  $('#view-feed').classList.toggle('hidden', name !== 'feed');
  $('#tab-feed').classList.toggle('active', name === 'feed');
  document.body.classList.toggle('feed-mode', name === 'feed');
  if (prev === 'feed' && name !== 'feed') {
    pauseFeed();
    if (!fromHistory) popLayer('feed');
  }
  if (name === 'lib') { libOrderKey = ''; renderLibrary(); }
  if (name === 'feed') {
    feedBackTo = prev === 'feed' ? 'add' : prev;
    if (!fromHistory) pushLayer('feed');
    renderFeed();
  }
}
$('#tab-add').addEventListener('click', () => setTab('add'));
$('#tab-lib').addEventListener('click', () => setTab('lib'));

function doneJobs() {
  // a reel stored on GitHub has no local file path, so only the server's playable flag decides
  return (state.jobs || []).filter(j => j.status === 'done' && j.playable !== false);
}

function renderFilters() {
  const box = $('#lib-filters');
  const cats = state.categories || [];
  const counts = {};
  doneJobs().forEach(j => { const c = j.category || ''; counts[c] = (counts[c] || 0) + 1; });
  box.innerHTML = '';
  const mk = (label, key, n) => {
    const b = document.createElement('button');
    b.type = 'button';
    b.className = 'fchip' + (activeCat === key ? ' active' : '');
    b.textContent = n ? `${label} (${n})` : label;
    b.addEventListener('click', () => { activeCat = key; libOrderKey = ''; renderLibrary(); });
    return b;
  };
  box.appendChild(mk('الكل', '__all__', doneJobs().length));
  cats.forEach(c => box.appendChild(mk(c, c, counts[c] || 0)));
  box.appendChild(mk('متنوّع', '', counts[''] || 0));
}

function renderLangFilters() {
  const box = $('#lib-lang-filters');
  if (!box) return;
  const all = doneJobs();
  const nAr = all.filter(j => langGroup(j) === 'ar').length;
  const nOther = all.length - nAr;
  box.innerHTML = '';
  const mk = (label, key, n) => {
    const b = document.createElement('button');
    b.type = 'button';
    b.className = 'fchip lchip' + (activeLang === key ? ' active' : '');
    b.textContent = n ? `${label} (${n})` : label;
    b.addEventListener('click', () => { activeLang = key; libOrderKey = ''; renderLibrary(); });
    return b;
  };
  box.appendChild(mk('اللغة: الكل', '__all__', all.length));
  box.appendChild(mk('عربي', 'ar', nAr));
  box.appendChild(mk('مش عربي', 'other', nOther));
}

function libCard(job) {
  const el = document.createElement('article');
  el.className = 'card';
  const cats = state.categories || [];
  const opts = ['<option value="">متنوّع</option>']
    .concat(cats.map(c => `<option value="${esc(c)}"${job.category === c ? ' selected' : ''}>${esc(c)}</option>`))
    .join('');
  el.innerHTML = `
    <div class="poster">
      ${(job.thumb_url || job.thumb)
        ? `<img src="${esc(thumbSrc(job))}" data-proxy="${esc(job.thumb || ('/t/' + job.id))}" alt="" loading="lazy" onerror="if(this.dataset.proxy&&this.src.indexOf(this.dataset.proxy)<0){this.src=this.dataset.proxy;}else{this.parentNode.classList.add('poster-ph');this.remove();}">`
        : `<span class="pframe-ph"></span>`}
      <span class="ph-glyph">▶</span>
      ${job.duration ? `<span class="dur">${fmtDur(job.duration)}</span>` : ''}
    </div>
    <div class="card-body">
      <div class="card-title">${esc(job.title || 'ريل')}</div>
      <div class="card-meta">${esc(job.author || '')} · ${fmtSize(job.bytes)}${srcLabel(job) ? ' · ' + srcLabel(job) : ''}${job.drive_link ? ' · <a href="' + esc(job.drive_link) + '" target="_blank" rel="noopener">درايف</a>' : ''}</div>
      <select class="cat-select">${opts}</select>
      <div class="card-actions">
        <a class="dl icon-btn" href="/d/${job.id}" download title="حفظ" aria-label="حفظ">⤓</a>
      </div>
    </div>`;
  el.querySelector('.cat-select').addEventListener('change', async (e) => {
    const val = e.target.value;
    try {
      await api('/api/jobs/' + job.id + '/category', { method: 'POST', body: JSON.stringify({ category: val }) });
      job.category = val;
      renderFilters();
    } catch (err) { setStatus('مش قادر أحفظ القسم', 'err'); }
  });
  el.querySelector('.poster').addEventListener('click', () => openPlayer(job.id));
  return el;
}

let libOrder = [];
let libOrderKey = '';

function libOrdered(list) {
  const key = activeCat + '|' + activeLang;
  if (key !== libOrderKey) { libOrderKey = key; libOrder = shuffledIds(list); }
  const rank = new Map(libOrder.map((id, i) => [id, i]));
  const at = (j) => (rank.has(j.id) ? rank.get(j.id) : 1e9);
  return list.filter(j => langGroup(j) === 'ar').sort((a, b) => at(a) - at(b))
    .concat(list.filter(j => langGroup(j) !== 'ar').sort((a, b) => at(a) - at(b)));
}

function pendingJobs() {
  return (state.jobs || []).filter(j => j.status === 'queued' || j.status === 'downloading');
}

function pendingCard(job) {
  const el = document.createElement('article');
  el.className = 'card pending';
  const src = thumbSrc(job);
  const pct = job.status === 'downloading' ? Math.round(job.progress || 0) + '%' : 'في الطابور';
  el.innerHTML = `
    <div class="poster">
      ${src ? `<img src="${esc(src)}" alt="" loading="lazy" onerror="this.parentNode.classList.add('poster-ph');this.remove()">` : '<span class="pframe-ph"></span>'}
      <span class="ph-glyph">⏳</span>
      <span class="dur">${pct}</span>
    </div>
    <div class="card-body">
      <div class="card-title">${esc(job.title || 'ريل')}</div>
      <div class="card-meta">${esc(job.author || '')} · بينزل</div>
    </div>`;
  return el;
}

function renderLibrary() {
  const grid = $('#lib-grid');
  const empty = $('#lib-empty');
  if (!grid) return;
  const all = doneJobs();
  let list = activeCat === '__all__' ? all : all.filter(j => (j.category || '') === activeCat);
  if (activeLang !== '__all__') list = list.filter(j => langGroup(j) === activeLang);
  list = libOrdered(list);
  grid.innerHTML = '';
  pendingJobs()
    .filter(j => activeCat === '__all__' || (j.category || '') === activeCat)
    .forEach(j => grid.appendChild(pendingCard(j)));
  list.forEach(j => grid.appendChild(libCard(j)));
  empty.classList.toggle('hidden', all.length > 0);
  $('#lib-count').textContent = all.length;
  renderFilters();
  renderLangFilters();
}

function renderCatModal() {
  const list = $('#cat-list');
  list.innerHTML = '';
  (state.categories || []).forEach(c => {
    const row = document.createElement('div');
    row.className = 'cat-row';
    row.innerHTML = `<span>${esc(c)}</span>
      <button class="ghost ren" type="button">تغيير</button>
      <button class="ghost del" type="button">مسح</button>`;
    row.querySelector('.ren').addEventListener('click', async () => {
      const name = prompt('اسم القسم الجديد', c);
      if (!name || name.trim() === c) return;
      try {
        const r = await api('/api/categories/rename', { method: 'POST', body: JSON.stringify({ from: c, to: name.trim() }) });
        state.categories = r.categories; renderCatModal(); await refreshJobs(); renderLibrary();
      } catch (err) { alert('مش قادر أغيّر الاسم'); }
    });
    row.querySelector('.del').addEventListener('click', async () => {
      if (!confirm('تمسح قسم «' + c + '»؟')) return;
      try {
        const r = await api('/api/categories/delete', { method: 'POST', body: JSON.stringify({ name: c }) });
        state.categories = r.categories; renderCatModal(); await refreshJobs(); renderLibrary();
      } catch (err) { alert('مش قادر أمسح القسم'); }
    });
    list.appendChild(row);
  });
}

const driveBtn = null;
if (driveBtn) driveBtn.addEventListener('click', () => {
  if (state.drive && state.drive.connected) { setStatus('درايف متصل. الفيديوهات بتترفع عليه لوحدها.', 'ok'); return; }
  if (state.drive && state.drive.ready === false) { setStatus('درايف لسه مش متظبط على السيرفر.', 'err'); return; }
  window.location.href = '/oauth/start';
});

$('#manage-cats').addEventListener('click', () => { renderCatModal(); $('#cat-modal').classList.remove('hidden'); });
$('#cat-close').addEventListener('click', () => $('#cat-modal').classList.add('hidden'));
$('#cat-add-btn').addEventListener('click', async () => {
  const name = $('#cat-new').value.trim();
  if (!name) return;
  try {
    const r = await api('/api/categories', { method: 'POST', body: JSON.stringify({ name }) });
    state.categories = r.categories;
    $('#cat-new').value = '';
    renderCatModal(); renderLibrary();
  } catch (err) { alert('مش قادر أضيف القسم'); }
});

/* ---------------- full-screen reels player ---------------- */
let playerObserver = null;

function playerList() {
  const all = doneJobs();
  return activeCat === '__all__' ? all : all.filter(j => (j.category || '') === activeCat);
}

function closePlayer() {
  const feed = $('#player-feed');
  feed.querySelectorAll('video').forEach(v => { v.pause(); v.removeAttribute('src'); v.load(); });
  feed.innerHTML = '';
  if (playerObserver) { playerObserver.disconnect(); playerObserver = null; }
  stopListen();
  clearNowPlaying();
  $('#player').classList.add('hidden');
  document.body.style.overflow = '';
}

function openPlayer(startId) {
  const list = playerList();
  if (!list.length) { setStatus('مفيش فيديوهات تشغّلها. حمّل فيديو الأول.', 'err'); return; }
  const feed = $('#player-feed');
  feed.innerHTML = '';
  list.forEach((job, i) => feed.appendChild(buildSlide(job, i === 0, true, feed)));
  $('#player').classList.remove('hidden');
  document.body.style.overflow = 'hidden';
  pushLayer('player');
  if (startId) {
    const idx = list.findIndex(j => j.id === startId);
    if (idx > 0) {
      const slide = feed.querySelectorAll('.slide')[idx];
      if (slide) feed.scrollTop = slide.offsetTop;
    }
  }
  playerObserver = new IntersectionObserver((entries) => {
    entries.forEach(entry => {
      const v = entry.target.querySelector('video');
      if (!v) return;
      if (document.hidden) return; // background playback: the screen being off is not "off screen"
      if (!(entry.isIntersecting && entry.intersectionRatio > 0.6)) {
        v.pause();
        if (listenOn && listenSlide === entry.target) stopListen();
      }
    });
  }, { root: feed, threshold: [0, 0.6, 1] });
  feed.querySelectorAll('.slide').forEach(s => playerObserver.observe(s));
}

$('#play-all').addEventListener('click', openPlayer);
function backFromPlayer() {
  if (!popLayer('player')) closePlayer();
}
$('#player-close').addEventListener('click', backFromPlayer);
document.addEventListener('keydown', (e) => {
  if (e.key === 'Escape' && !$('#player').classList.contains('hidden')) backFromPlayer();
});

/* ---------------- feed tab ---------------- */
function feedMatches(job, q) {
  if (!q) return true;
  const hay = [job.title, job.author, job.category, job.note].filter(Boolean).join(' ').toLowerCase();
  return q.toLowerCase().split(/\s+/).every(w => hay.includes(w));
}

function buildSlide(job, withHint, withCat, container) {
  const slide = document.createElement('section');
  slide.className = 'slide';
  const cats = state.categories || [];
  const opts = ['<option value="">متنوّع</option>']
    .concat(cats.map(c => `<option value="${esc(c)}"${job.category === c ? ' selected' : ''}>${esc(c)}</option>`))
    .join('');
  slide.innerHTML = `
    <video src="${esc(job.media_url || ('/f/' + job.id))}" data-proxy="/f/${job.id}" playsinline loop preload="metadata" muted></video>
    <div class="pmeta">
      <div class="ptitle">${esc(job.title || 'ريل')}</div>
      <div class="prow">
        ${withCat ? `<select class="cat-select">${opts}</select>` : ''}
        <button class="listen-btn" type="button" aria-pressed="false" title="اسمع الريل والصوت شغال والشاشة مقفولة">استمع</button>
        <a class="dl icon-btn" href="/d/${job.id}" download title="حفظ" aria-label="حفظ">⤓</a>
      </div>
    </div>`;
  if (withHint) slide.insertAdjacentHTML('beforeend', '<span class="phint">اسحب لفوق للريل اللي بعده</span>');
  slide.insertAdjacentHTML('beforeend', '<button class="pbig" type="button" aria-label="تشغيل">▶</button>');
  const video = slide.querySelector('video');
  slide._job = job;
  const big = slide.querySelector('.pbig');
  video.addEventListener('error', () => {
    const proxy = video.dataset.proxy;
    if (proxy && video.getAttribute('src') !== proxy) video.setAttribute('src', proxy);
  });
  const sel = slide.querySelector('.cat-select');
  if (sel) sel.addEventListener('change', async (e) => {
    const val = e.target.value;
    try {
      await api('/api/jobs/' + job.id + '/category', { method: 'POST', body: JSON.stringify({ category: val }) });
      job.category = val; renderLibrary(); renderFilters();
    } catch (err) { setStatus('مش قادر أحفظ القسم', 'err'); }
  });
  const setPlaying = (on) => {
    big.classList.toggle('hidden', on);
    slide.classList.toggle('playing', on);
  };
  const play = () => {
    if (listenOn && listenSlide === slide) { backToVideo(slide); return; }
    video.muted = false; video.play().then(() => setPlaying(true)).catch(() => { video.muted = true; video.play().then(() => setPlaying(true)).catch(() => {}); });
  };
  big.addEventListener('click', play);
  const listenBtn = slide.querySelector('.listen-btn');
  if (listenBtn) listenBtn.addEventListener('click', (e) => {
    e.stopPropagation();
    if (listenOn && listenSlide === slide) backToVideo(slide);
    else startListen(slide);
  });
  video.addEventListener('click', () => {
    if (listenOn && listenSlide === slide) { backToVideo(slide); return; }
    if (video.paused) play(); else { video.pause(); setPlaying(false); }
  });
  video.addEventListener('play', () => {
    // a video that is not the one on screen must never take over the lock screen
    // (a slow play() can land after the viewer already swiped to the next reel)
    const box = container || slide.parentNode;
    if (box && box.getBoundingClientRect) {
      const r = slide.getBoundingClientRect(), c = box.getBoundingClientRect();
      const overlap = Math.min(r.bottom, c.bottom) - Math.max(r.top, c.top);
      const shown = overlap > 0 && overlap / Math.min(r.height || 1, c.height || 1) > 0.15;
      if (!shown) { video.pause(); return; }
    }
    setPlaying(true);
    setNowPlaying(video, job, box);
  });
  video.addEventListener('pause', () => { setPlaying(false); syncPlaybackState(); });
  video.addEventListener('playing', () => { syncPlaybackState(); pushPosition(); });
  video.addEventListener('timeupdate', pushPosition);
  video.addEventListener('durationchange', pushPosition);
  return slide;
}

function mountSlides(container, list, withHint, withCat) {
  container.innerHTML = '';
  list.forEach((job, i) => container.appendChild(buildSlide(job, withHint && i === 0, withCat, container)));
  const obs = new IntersectionObserver((entries) => {
    entries.forEach(en => {
      const v = en.target.querySelector('video');
      if (!v) return;
      if (document.hidden) return; // background playback: the screen being off is not "off screen"
      if (!(en.isIntersecting && en.intersectionRatio > 0.6)) {
        v.pause();
        if (listenOn && listenSlide === en.target) stopListen();
      }
    });
  }, { root: container, threshold: [0, 0.6, 1] });
  container.querySelectorAll('.slide').forEach(s => obs.observe(s));
  return obs;
}

let feedObserver = null;
let feedOrders = {};

function shuffledIds(list) {
  const a = list.map(j => j.id);
  for (let i = a.length - 1; i > 0; i--) {
    const j = Math.floor(Math.random() * (i + 1));
    [a[i], a[j]] = [a[j], a[i]];
  }
  return a;
}

function orderByFeed(list, bucket) {
  bucket = bucket || 'all';
  if (!feedOrders[bucket]) feedOrders[bucket] = shuffledIds(list);
  const order = feedOrders[bucket];
  const rank = new Map(order.map((id, i) => [id, i]));
  const known = list.filter(j => rank.has(j.id)).sort((a, b) => rank.get(a.id) - rank.get(b.id));
  const fresh = list.filter(j => !rank.has(j.id));
  fresh.forEach((j) => order.splice(Math.floor(Math.random() * (order.length + 1)), 0, j.id));
  return known.concat(fresh);
}

function renderFeed(reshuffle) {
  const box = $('#feed-scroll');
  if (!box) return;
  const q = ($('#feed-q') && $('#feed-q').value || '').trim();
  let list = doneJobs().filter(j => srcOf(j) === 'feed' && feedMatches(j, q));
  if (reshuffle) feedOrders = {};
  if (!q) {
    list = orderByFeed(list.filter(j => langGroup(j) === 'ar'), 'ar')
      .concat(orderByFeed(list.filter(j => langGroup(j) !== 'ar'), 'other'));
  }
  if (feedObserver) { feedObserver.disconnect(); feedObserver = null; }
  $('#feed-empty').classList.toggle('hidden', doneJobs().filter(j => srcOf(j) === 'feed').length > 0);
  if (!list.length) { box.innerHTML = ''; return; }
  feedObserver = mountSlides(box, list, true, false);
}

function pauseFeed() {
  const box = $('#feed-scroll');
  if (box) box.querySelectorAll('video').forEach(v => v.pause());
  if (listenOn) stopListen();
  if (nowPlaying && box && box.contains(nowPlaying.video)) clearNowPlaying();
}

let feedBackTo = 'add';
const feedBack = $('#feed-back');
if (feedBack) feedBack.addEventListener('click', () => {
  if (!popLayer('feed')) setTab(feedBackTo || 'add', true);
});

const feedQ = $('#feed-q');
if (feedQ) feedQ.addEventListener('input', () => renderFeed());

$('#tab-feed').addEventListener('click', () => { setTab('feed'); renderFeed(true); });


/* ---------------- on-demand refresh ---------------- */
const refreshBtn = $('#feed-refresh');
async function refreshStatus() {
  try {
    const r = await api('/api/refresh');
    if (!refreshBtn) return;
    if (r.wait_seconds > 0) {
      refreshBtn.disabled = true;
      refreshBtn.textContent = 'استنى ' + Math.ceil(r.wait_seconds / 60) + ' د';
    } else {
      refreshBtn.disabled = false;
      refreshBtn.textContent = 'تحديث';
    }
    if (r.pending) $('#feed-refresh-msg').textContent = 'طلب التحديث وصل، الفيد بيتجمع دلوقتي…';
  } catch (err) { /* ignore */ }
}
if (refreshBtn) refreshBtn.addEventListener('click', async () => {
  const msg = $('#feed-refresh-msg');
  msg.className = 'status';
  try {
    const r = await api('/api/refresh', { method: 'POST', body: '{}' });
    msg.className = 'status ok';
    msg.textContent = 'تم. الفيد هيتحدّث في خلال دقايق، وفضل لك ' + r.left_today + ' تحديث النهاردة.';
    refreshStatus();
    setTimeout(() => { refreshJobs(); }, 20000);
  } catch (err) {
    msg.className = 'status err';
    msg.textContent = err.message.indexOf('429') >= 0 ? 'لسه بدري، جرّب بعد شوية.' : 'مش قادر أطلب تحديث دلوقتي.';
    refreshStatus();
  }
});
setInterval(refreshStatus, 30000);
setInterval(() => { if (!document.hidden) refreshJobs(); }, 10000);
refreshStatus();


/* ---------------- clear all ---------------- */
const clearAllBtn = $('#clear-all');
if (clearAllBtn) clearAllBtn.addEventListener('click', async () => {
  const driveOn = !!(state.drive && state.drive.connected);
  const msg = driveOn
    ? 'هيتمسح كل حاجة:\n• كل الريلز من المكتبة\n• نسخ السيرفر المؤقتة\n• نسخ درايف اللي التطبيق رفعها في مجلد «ريلز»\n\nمش هينفع نرجّعها. تكمّل؟'
    : 'هيتمسح كل حاجة: كل الريلز من المكتبة ونسخ السيرفر المؤقتة.\n\nمش هينفع نرجعها. تكمّل؟';
  if (!confirm(msg)) return;
  try {
    const r = await api('/api/jobs/all', { method: 'DELETE', body: JSON.stringify({ drive: driveOn }) });
    feedOrders = {};
    await refreshJobs();
    renderLibrary(); renderFeed(true);
    setStatus('اتمسح. مساحة نضيفة: ' + r.server_files_removed + ' ملف من السيرفر' + (driveOn ? ' و' + r.drive_files_removed + ' من درايف' : ''), 'ok');
  } catch (err) {
    setStatus('مش قادر أمسح: ' + err.message, 'err');
  }
});

/* ---------------- installable app (PWA) ---------------- */
if ('serviceWorker' in navigator) {
  window.addEventListener('load', () => {
    navigator.serviceWorker.register('/sw.js').catch(() => { /* ignore: app works without it */ });
  });
}
