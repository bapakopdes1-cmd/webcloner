const $ = (id) => document.getElementById(id);

function fmtBytes(n) {
  if (n === null || n === undefined) return '0 KB';
  if (n < 1024) return `${n} B`;
  if (n < 1024 * 1024) return `${(n / 1024).toFixed(1)} KB`;
  return `${(n / 1024 / 1024).toFixed(2)} MB`;
}
function fmtTime(ts) {
  if (!ts) return '—';
  const d = new Date(ts * 1000);
  const diff = (Date.now() - d) / 1000;
  if (diff < 60) return 'baru saja';
  if (diff < 3600) return `${Math.floor(diff / 60)} menit lalu`;
  if (diff < 86400) return `${Math.floor(diff / 3600)} jam lalu`;
  return d.toLocaleDateString('id-ID');
}
function escapeHtml(s) {
  return String(s).replace(/[&<>"']/g, (c) => ({
    '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;'
  }[c]));
}

let smoothTimer = null;

function setProgress(percent, stage) {
  percent = Math.max(1, Math.min(100, percent));
  $('progress-fill').style.width = percent + '%';
  $('progress-percent').textContent = percent + '%';
  if (stage) $('progress-stage').textContent = stage;
}

function startSmoothProgress() {
  // animasi halus di antara event server
  let current = 1;
  stopSmoothProgress();
  smoothTimer = setInterval(() => {
    // naik pelan sampai maks 95 sebelum 100 dari server
    if (current < 95) {
      const inc = current < 30 ? 1.5 : current < 60 ? 0.8 : 0.4;
      current = Math.min(95, current + inc);
      setProgress(current, null);
    }
  }, 250);
}
function stopSmoothProgress() {
  if (smoothTimer) { clearInterval(smoothTimer); smoothTimer = null; }
}

$('btn').addEventListener('click', async () => {
  let url = $('url').value.trim();
  if (!url) return;
  if (!/^https?:\/\//i.test(url)) url = 'https://' + url;

  const btn = $('btn');
  btn.disabled = true;
  btn.textContent = 'Mengambil kode...';

  // Sembunyikan semua hasil lama — yang muncul CUMAN progress
  $('empty-state').classList.add('hidden');
  $('result-content').classList.add('hidden');
  $('progress-box').classList.remove('hidden');
  setProgress(1, 'memulai...');

  $('summary-body').innerHTML = '';
  $('api-list').innerHTML = '';
  $('manifest').textContent = '';

  const clickSel = $('opt-click').value.split(',').map(s => s.trim()).filter(Boolean);
  const body = {
    url,
    wait_ms: parseInt($('opt-wait').value) || 4000,
    auto_scroll: $('opt-scroll').checked,
    max_pages: parseInt($('opt-pages').value) || 5,
    depth: parseInt($('opt-depth').value) || 1,
    click_selectors: clickSel,
  };

  let donePayload = null;

  try {
    const resp = await fetch('/api/clone/stream', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(body),
    });

    if (!resp.ok) {
      let errMsg = 'gagal';
      try { const j = await resp.json(); errMsg = j.detail || j.error || 'gagal'; } catch {}
      throw new Error(errMsg);
    }

    startSmoothProgress();

    const reader = resp.body.getReader();
    const decoder = new TextDecoder();
    let buf = '';

    while (true) {
      const { done, value } = await reader.read();
      if (done) break;
      buf += decoder.decode(value, { stream: true });
      let idx;
      while ((idx = buf.indexOf('\n')) >= 0) {
        const line = buf.slice(0, idx).trim();
        buf = buf.slice(idx + 1);
        if (!line) continue;

        let msg;
        try { msg = JSON.parse(line); } catch { continue; }

        if (msg.type === 'progress') {
          setProgress(msg.percent, msg.stage || null);
        } else if (msg.type === 'done') {
          donePayload = msg;
        } else if (msg.type === 'error') {
          throw new Error(msg.message || 'clone gagal');
        }
      }
    }

    stopSmoothProgress();

    if (!donePayload) throw new Error('server tidak mengirim hasil');

    // 100% → tampilkan hasil + tombol download
    setProgress(100, 'selesai');

    // kasih 300ms biar transisi progress terlihat penuh
    await new Promise(r => setTimeout(r, 300));

    $('progress-box').classList.add('hidden');
    $('result-content').classList.remove('hidden');

    const m = donePayload.manifest;
    $('status').textContent = `✓ selesai — ${fmtBytes(donePayload.zip_size)} ZIP siap diunduh`;
    $('status').classList.remove('error');

    $('summary-body').innerHTML = `
      <div><span class="k">halaman</span><br><span class="v">${m.pages.length}</span></div>
      <div><span class="k">resource</span><br><span class="v">${m.resources.length}</span></div>
      <div><span class="k">API call</span><br><span class="v">${m.api_calls.length}</span></div>
      <div><span class="k">total</span><br><span class="v">${fmtBytes(m.total_bytes)}</span></div>
    `;
    $('dl').href = donePayload.download_url;

    const apiList = $('api-list');
    if (m.api_calls.length) {
      for (const a of m.api_calls) {
        const div = document.createElement('div');
        div.className = 'api-item';
        div.innerHTML = `<span class="m">${a.method}</span>
          <span class="u">${escapeHtml(a.url)}</span>
          <span class="s">${a.status ?? '—'}</span>`;
        apiList.appendChild(div);
      }
    } else {
      apiList.innerHTML = '<div class="history-empty">tidak ada API call tertangkap</div>';
    }

    $('manifest').textContent = JSON.stringify(m, null, 2).slice(0, 40000);

    loadHistory();
  } catch (e) {
    stopSmoothProgress();
    $('progress-box').classList.add('hidden');
    $('result-content').classList.remove('hidden');
    $('status').textContent = 'error: ' + e.message;
    $('status').classList.add('error');
  } finally {
    btn.disabled = false;
    btn.textContent = 'Generate';
  }
});

async function loadHistory() {
  try {
    const r = await fetch('/api/history?limit=20');
    const d = await r.json();
    const list = $('history-list');
    $('history-count').textContent = d.count;

    if (!d.history.length) {
      list.innerHTML = '<div class="history-empty">belum ada riwayat</div>';
      return;
    }

    list.innerHTML = '';
    for (const h of d.history) {
      const item = document.createElement('div');
      item.className = 'history-item';
      item.innerHTML = `
        <div class="h-dot"></div>
        <div class="h-main">
          <div class="h-url">${escapeHtml(h.target)}</div>
          <div class="h-meta">${fmtTime(h.time)} · ${fmtBytes(h.bytes)}</div>
        </div>
        <div class="h-actions">
          <a class="h-btn dl" href="${h.download_url}" title="unduh ZIP">⬇</a>
          <button class="h-btn del" title="hapus" data-id="${h.job_id}">✕</button>
        </div>
      `;
      item.querySelector('.h-url').addEventListener('click', () => {
        $('url').value = h.target;
        $('url').focus();
        window.scrollTo({ top: 0, behavior: 'smooth' });
      });
      item.querySelector('.del').addEventListener('click', async (ev) => {
        ev.stopPropagation();
        const id = ev.currentTarget.dataset.id;
        if (!confirm('hapus job ini?')) return;
        try {
          await fetch('/api/history/' + id, { method: 'DELETE' });
          loadHistory();
        } catch (e) {
          console.error(e);
        }
      });
      list.appendChild(item);
    }
  } catch (e) {
    console.error('history fail', e);
  }
}

loadHistory();
setInterval(loadHistory, 60000);
