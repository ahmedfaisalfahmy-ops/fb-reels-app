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
        <button class="dl" type="button">تحميل</button>
        <button class="pv" type="button">معاينة</button>
      </div>
    </div>`;
  el.querySelector('.dl').addEventListener('click', async (e) => {
    const btn = e.currentTarget;
    btn.disabled = true; btn.textContent = 'في التحميلات';
    try {
      await api('/api/jobs', { method: 'POST', body: JSON.stringify({ items: [item] }) });
      await refreshJobs();
    } catch (err) { btn.textContent = 'تحميل'; btn.disabled = false; setStatus('مش قادر أضيف التحميل: ' + err.message, 'err'); }
  });
  el.querySelector('.pv').addEventListener('click', async () => {
    const poster = el.querySelector('.poster');
    if (poster.querySelector('video')) return;
    poster.classList.add('skeleton');
    try {
      const r = await api('/api/preview?url=' + encodeURIComponent(item.webpage_url || item.url));
      poster.classList.remove('skeleton');
      poster.innerHTML = `<video src="${esc(r.url)}" controls autoplay playsinline></video>`;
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
    done: ['جاهز', 'done'], error: ['فشل', 'error'], expired: ['اتمسح', '']
  };
  const [label, cls] = map[status] || [status, ''];
  return `<span class="chip ${cls}">${label}</span>`;
}

function jobRow(job) {
  const el = document.createElement('div');
  el.className = 'job';
  const pct = job.status === 'done' ? 100 : (job.progress || 0);
  el.innerHTML = `
    <img class="job-thumb" src="${esc(job.thumb || '')}" alt="">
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

function renderJobs() {
  const wrap = $('#queue-wrap');
  const list = $('#queue');
  const jobs = state.jobs || [];
  if (!jobs.length) { wrap.classList.add('hidden'); return; }
  wrap.classList.remove('hidden');
  list.innerHTML = '';
  jobs.forEach(j => list.appendChild(jobRow(j)));
  const anyDone = jobs.some(j => j.status === 'done');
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
    if (s.config && s.config.keep_hours) $('#keep').textContent = s.config.keep_hours;
    renderJobs();
  } catch (err) {
    if (err.message !== 'unauth') showGate();
  }
}
boot();
