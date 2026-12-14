// ── Competitors (Phase 6 simplified stores + legacy followed targets) ──
let targetsAll = [];
let compMode = 'stores';
let compDays = 30;
let compStoresAll = [];
let compActiveDomain = '';
let compActiveProfile = null;
let _compSearchTimer = null;

const COMP_COLORS = ['#2c6e63', '#8b4fc9', '#2f6fde', '#ee6b2d', '#d6453d', '#0f766e', '#b45309'];

async function loadTargets() {
  const r = await fetch('/api/targets' + adminUserParam('?')); const d = await r.json();
  const note = document.getElementById('schedule-off-note');
  if (note) note.classList.toggle('hidden', !!d.schedule_enabled);
  targetsAll = d.targets || [];
  const fc = document.getElementById('comp-followed-count');
  if (fc) fc.textContent = targetsAll.length;
  if (typeof catLoad === 'function') await catLoad();
  renderTargets();
  if (compMode === 'stores') {
    loadCompetitorStores();
  }
}

function renderTargets() {
  const el = document.getElementById('targets-list');
  const all = targetsAll;
  const list = all.filter(t => typeof catMatches !== 'function' || catMatches('target', t.id));
  document.getElementById('targets-count').innerText = all.length
    ? (list.length !== all.length ? `(${list.length} من ${all.length})` : `(${all.length})`) : '';
  if (!list.length) {
    el.innerHTML = all.length
      ? '<tr><td colspan="6" class="text-center py-8 text-slate-400 font-semibold">لا منافسين في هذا التصنيف.</td></tr>'
      : '<tr><td colspan="6" class="text-center py-8 text-slate-400 font-semibold">لا يوجد منافسون بعد. أضف أول صفحة أو متجر بالأعلى، أو تتبّع صفحة من إضافة المتصفح.</td></tr>';
    return;
  }
  const typeBadge = {
    page: 'bg-violet-50 text-violet-700 border-violet-200',
    domain: 'bg-emerald-50 text-emerald-700 border-emerald-200',
    keyword: 'bg-sky-50 text-sky-700 border-sky-200',
    custom_url: 'bg-amber-50 text-amber-700 border-amber-200'
  };
  const typeAr = { page: 'صفحة', domain: 'متجر', keyword: 'كلمة', custom_url: 'رابط مخصص' };

  el.innerHTML = list.map(t => {
    // User-typed values: escaped for HTML and passed to handlers via data-*.
    const dataAttrs = `data-id="${Number(t.id)}" data-type="${escT(t.type)}" data-val="${escT(t.target_value)}" data-label="${escT(t.label || t.target_value)}"`;
    const adsCount = t.ads_count || 0;
    const act = t.activity;
    const activityCell = act
      ? `<div class="flex items-center gap-2">
           <span class="text-lg font-black num ${act.active_ads_count != null ? 'text-blue-700' : 'text-slate-300'}">${act.active_ads_count != null ? act.active_ads_count : '—'}</span>
           <span class="text-[10px] text-slate-500 leading-tight">إعلان نشط<br>${act.last_snapshot_at ? new Date(act.last_snapshot_at).toLocaleDateString('ar-DZ') : 'لا لقطات بعد'}</span>
         </div>
         <div class="w-28">${trackedSparkline(act.snapshots)}</div>`
      : '<span class="text-[11px] text-slate-400">—</span>';
    return `
    <tr class="hover:bg-slate-50/80 transition ${t.enabled ? '' : 'opacity-60'}">
      <td class="py-3 px-5"><span class="text-[10px] px-2.5 py-0.5 rounded-full font-bold border ${typeBadge[t.type] || 'bg-slate-100 text-slate-700'}">${typeAr[t.type] || escT(t.type)}</span>
        ${t.source === 'extension' ? '<div class="text-[10px] text-slate-400 mt-1">🧩 من الإضافة</div>' : ''}</td>
      <td class="px-5 py-2">
        <div class="flex items-center gap-2">
          <div class="font-bold text-[#102a56] hover:text-blue-600 cursor-pointer flex items-center gap-1.5 transition text-sm" ${dataAttrs} onclick="filterByTargetEl(this)" title="انقر لعرض إعلانات هذا المنافس فقط">
            <span>${escT(t.label || t.target_value)}</span>
            <span class="text-blue-500 text-xs">↗</span>
          </div>
          ${adsCount > 0 ? `<span class="text-[10px] px-2 py-0.5 rounded-full bg-emerald-50 text-emerald-700 border border-emerald-200 num font-bold">${adsCount} إعلان</span>` : `<span class="text-[10px] px-2 py-0.5 rounded-full bg-slate-100 text-slate-500 num">0</span>`}
        </div>
        <div class="text-[11px] text-slate-500 truncate max-w-xs font-mono">${escT(t.target_value)}</div>
        ${typeof catTagsHtml === 'function' ? `<div class="flex flex-wrap gap-1 mt-1">${catTagsHtml('target', t.id)}</div>` : ''}
        ${isAdmin() && !currentAdminUserFilter() ? `<div class="text-[10px] text-slate-400 mt-0.5" dir="ltr">👤 ${(t.tracked_by || []).map(escT).join('، ') || '—'}</div>` : ''}
      </td>
      <td class="px-5">${activityCell}</td>
      <td class="px-5 text-xs num text-slate-600 font-medium">كل ${t.interval_hours || 12} س</td>
      <td class="px-5 text-xs text-slate-500 font-mono">${t.last_scraped_at ? t.last_scraped_at.slice(0, 16).replace('T', ' ') : 'لم يُفحص بعد'}</td>
      <td class="px-5 text-center">
        <div class="flex items-center justify-center gap-2 flex-wrap">
          <button ${dataAttrs} onclick="filterByTargetEl(this)" class="text-xs px-2.5 py-1 rounded-lg bg-white hover:bg-[#eef6ff] text-[#174ea6] border border-[#9fbbe0] font-bold transition shadow-sm">👁️ إعلاناته</button>
          <button ${dataAttrs} onclick="openTargetActivityEl(this)" class="text-xs px-2.5 py-1 rounded-lg bg-white hover:bg-[#eef6ff] text-slate-700 border border-[#cfe0f5] font-bold transition shadow-sm">📈 سجل النشاط</button>
          ${typeof catButtonHtml === 'function' ? catButtonHtml('target', t.id) : ''}
          <button onclick="scanTarget(${t.id})" class="text-xs px-2.5 py-1 rounded-lg bg-emerald-600 hover:bg-emerald-700 text-white font-bold transition shadow-sm">⚡ فحص الآن</button>
          <input type="checkbox" ${t.enabled ? 'checked' : ''} onchange="toggleTarget(${t.id}, this.checked)" title="تفعيل/إيقاف الفحص الدوري" class="cursor-pointer rounded text-blue-600">
          <button onclick="delTarget(${t.id})" class="text-rose-600 hover:text-rose-700 text-xs px-1.5 font-bold" title="إلغاء التتبع">✕</button>
        </div>
      </td>
    </tr>`;
  }).join('');
}

function filterByTargetEl(el) {
  const d = el.dataset;
  filterByTarget(Number(d.id), d.type, d.val, d.label);
}

function currentAdminUserFilter() {
  const sel = document.getElementById('admin-user-filter');
  return sel ? sel.value : '';
}

async function scanAllTargets() {
  const r = await fetch('/api/targets/scan-all' + adminUserParam('?'), { method: 'POST' });
  const d = await r.json();
  alert(d.enqueued ? `⚡ تمت إضافة ${d.enqueued} فحص إلى قائمة الانتظار.` : 'كل منافسيك في قائمة الانتظار بالفعل أو معطّلون.');
  loadTargets();
}

async function addTarget() {
  const type = document.getElementById('new-target-type').value;
  const val = document.getElementById('new-target-value').value.trim();
  const label = document.getElementById('new-target-label').value.trim();
  const interval = parseFloat(document.getElementById('new-target-interval').value) || 12;
  if (!val) return alert('الرجاء إدخال الهدف أولاً');

  const r = await fetch('/api/targets', {
    method: 'POST', headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({ type: type, target_value: val, label: label, interval_hours: interval, country: 'DZ' })
  });
  const d = await r.json();
  if (!d.ok) return alert(d.error || 'فشلت الإضافة');
  document.getElementById('new-target-value').value = '';
  document.getElementById('new-target-label').value = '';
  loadTargets();
  alert('✅ تمت الإضافة — بدأ أول فحص لهذا المنافس.');
}

async function delTarget(id) {
  const everyone = isAdmin() && !currentAdminUserFilter();
  if (!confirm(everyone ? 'حذف هذا المنافس لجميع المستخدمين؟' : 'إلغاء تتبّع هذا المنافس؟')) return;
  await fetch('/api/targets/' + id + adminUserParam('?'), { method: 'DELETE' });
  loadTargets();
}
async function toggleTarget(id, en) {
  await fetch('/api/targets/' + id + adminUserParam('?'), { method: 'PATCH', headers: {'Content-Type': 'application/json'}, body: JSON.stringify({ enabled: en }) });
  loadTargets();
}
async function scanTarget(id) {
  const r = await fetch('/api/targets/' + id + '/scan' + adminUserParam('?'), { method: 'POST' });
  const d = await r.json();
  if (d.already_queued) alert('⏳ هذا المنافس في قائمة الانتظار بالفعل.');
  else if (d.ok) alert('⚡ تمت إضافة الفحص إلى قائمة الانتظار — سيقارن النتائج ويعلّم الإعلانات المتوقفة.');
}

function trackDomain(dom) {
  showTab('targets');
  setCompetitorsMode('followed');
  document.getElementById('new-target-type').value = 'domain';
  document.getElementById('new-target-value').value = dom;
  document.getElementById('new-target-label').value = dom;
}
function trackPage(pid, name) {
  showTab('targets');
  setCompetitorsMode('followed');
  document.getElementById('new-target-type').value = 'page';
  document.getElementById('new-target-value').value = pid;
  document.getElementById('new-target-label').value = name || pid;
}

// ── Tracked pages (browser extension) ──
function trackedSparkline(snaps){
  const vals = (snaps||[]).map(s => Number(s.active_ads_count||0));
  if (vals.length < 2) return '';
  const w = 200, h = 40, max = Math.max(1, ...vals), step = w/(vals.length-1);
  const pts = vals.map((v,i) => `${(i*step).toFixed(1)},${(h-(v/max)*(h-6)-3).toFixed(1)}`).join(' ');
  return `<svg viewBox="0 0 ${w} ${h}" class="w-full h-10 mt-1"><polyline fill="none" stroke="#2563eb" stroke-width="2" points="${pts}"/></svg>`;
}
function pageAdsUrl(pid){
  return `https://www.facebook.com/ads/library/?active_status=active&ad_type=all&country=ALL&is_targeted_country=false&media_type=all&search_type=page&sort_data[mode]=total_impressions&sort_data[direction]=desc&view_all_page_id=${encodeURIComponent(pid)}`;
}
async function toggleSnapshots(pid){
  const box = document.getElementById('snap-'+pid);
  if (!box) return;
  if (!box.classList.contains('hidden')) { box.classList.add('hidden'); return; }
  try {
    const r = await fetch('/api/tracked-pages/'+encodeURIComponent(pid)+'/snapshots'); const d = await r.json();
    const snaps = d.snapshots || [];
    box.innerHTML = snaps.length
      ? '<div class="max-h-44 overflow-auto border border-[#cfe0f5] rounded-xl mt-1"><table class="w-full text-xs"><thead class="bg-slate-50 text-slate-500"><tr><th class="text-right px-2 py-1.5 font-bold">الوقت</th><th class="text-right px-2 font-bold">نشط</th><th class="text-right px-2 font-bold">إجمالي</th></tr></thead><tbody>' +
        snaps.map(s => `<tr class="border-t border-slate-100"><td class="px-2 py-1 font-mono">${new Date(s.captured_at).toLocaleString('ar')}</td><td class="px-2 num font-bold text-emerald-700">${s.active_ads_count}</td><td class="px-2 num text-slate-600">${s.total_ads_count}</td></tr>`).join('') +
        '</tbody></table></div>'
      : '<div class="text-xs text-slate-400 py-3 text-center">لا لقطات محفوظة بعد.</div>';
    box.classList.remove('hidden');
  } catch (e) { box.textContent = 'تعذر تحميل اللقطات'; box.classList.remove('hidden'); }
}

// ── competitor activity timeline ──────────────────────────────────────
function openTargetActivityEl(el) {
  openActivity('/api/targets/' + encodeURIComponent(el.dataset.id) + '/activity',
    el.dataset.label || 'سجل النشاط');
}
function openGlobalActivityEl(el) {
  openActivity('/api/global/targets/' + encodeURIComponent(el.dataset.id) + '/activity',
    el.dataset.label || 'سجل النشاط');
}
function closeActivityModal() {
  const m = document.getElementById('activity-modal');
  if (m) { m.classList.add('hidden'); m.classList.remove('flex'); }
}
function _actFmt(v) {
  if (!v) return '—';
  const d = new Date(v);
  return isNaN(d.getTime()) ? escT(String(v).slice(0, 16).replace('T', ' ')) : d.toLocaleString('ar-DZ');
}
function _actChip(label, value, tone) {
  return `<div class="rounded-xl border ${tone} px-3 py-2">
    <div class="text-[10px] font-bold opacity-80">${label}</div>
    <div class="text-lg font-black num">${value || 0}</div></div>`;
}
function _actDate(v) {
  if (!v) return '—';
  return String(v).slice(0, 10);
}
function _actAdRow(a) {
  const status = a.current_active
    ? { label: 'نشط الآن', cls: 'bg-emerald-100 text-emerald-800 border-emerald-200' }
    : (a.current_active === false
      ? { label: 'متوقف', cls: 'bg-rose-100 text-rose-800 border-rose-200' }
      : { label: 'غير معروف', cls: 'bg-slate-100 text-slate-600 border-slate-200' });
  const periods = (a.periods || []).map(p => {
    const start = _actDate(p.start);
    const end = p.open ? 'الآن' : _actDate(p.end);
    const extra = p.open ? 'يعمل الآن' : 'متوقف';
    const detected = (!p.open && p.stop_detected_at)
      ? ` · اكتُشف التوقف: ${_actDate(p.stop_detected_at)}` : '';
    return `<div class="text-[11px] text-slate-600 flex gap-1.5">
      <span class="text-slate-400">•</span>
      <span>من <b class="font-mono">${start}</b> إلى <b class="font-mono">${end}</b>
      — ${extra} · <b class="num">${p.days || 0}</b> يوم${detected}</span></div>`;
  }).join('');
  const notes = [];
  if (a.last_stop_at) notes.push(`آخر توقف: ${_actDate(a.last_stop_at)}` +
    (a.last_stop_detected_at ? ` (اكتُشف: ${_actDate(a.last_stop_detected_at)})` : ''));
  if (a.relaunch_of) {
    const old = (a.periods || []).find(p => p.relaunch_of);
    notes.push(`بديل لإعلان توقف سابقاً: ${escT(a.relaunch_of)}` +
      (old && old.previous_stopped_at ? ` (توقف: ${_actDate(old.previous_stopped_at)})` : ''));
  }
  if ((a.relaunched_by || []).length) {
    notes.push(`أُعيد إطلاقه بإعلان جديد: ${a.relaunched_by.map(escT).join('، ')}`);
  }
  const adUrl = 'https://www.facebook.com/ads/library/?id=' + encodeURIComponent(a.ad_id || '');
  const body = escT(String(a.body || '').slice(0, 130));
  return `<div class="px-4 py-3 border-b border-slate-100">
    <div class="flex items-center justify-between gap-2 flex-wrap">
      <div class="flex items-center gap-2 min-w-0">
        <span class="text-[10px] font-bold px-2 py-0.5 rounded-full border ${status.cls}">${status.label}</span>
        <span class="text-[12px] font-bold text-[#102a56] truncate">${escT(a.page_name || 'إعلان')}</span>
        <span class="text-[10px] text-slate-400 font-mono">${escT(a.ad_id || '')}</span>
      </div>
      <div class="text-[10px] text-slate-500 font-bold">
        الدورات: <b class="num">${a.cycles || 0}</b> · إجمالي التشغيل: <b class="num">${a.total_running_days || 0}</b> يوم
      </div>
    </div>
    ${body ? `<div class="text-[11.5px] text-slate-700 mt-1 line-clamp-1">${body}</div>` : ''}
    <div class="mt-1.5 space-y-0.5">${periods || '<div class="text-[11px] text-slate-400">لا فترات مسجلة بعد.</div>'}</div>
    ${notes.length ? `<div class="text-[10.5px] text-slate-600 mt-1">${notes.join(' · ')}</div>` : ''}
    <div class="flex gap-3 mt-1 text-[10.5px] font-bold">
      ${a.ad_id ? `<a href="${adUrl}" target="_blank" rel="noopener" class="text-blue-700 hover:underline">فتح الإعلان</a>` : ''}
      ${a.link_url ? `<a href="${escT(a.link_url)}" target="_blank" rel="noopener" class="text-slate-600 hover:underline">رابط المنتج</a>` : ''}
    </div>
  </div>`;
}
function _actEvent(e) {
  const d = e.detail || {};
  const isStop = e.event === 'stopped';
  const isResume = e.event === 'resumed';
  const tone = isStop
    ? { box: 'border-rose-200 bg-rose-50', text: 'text-rose-800' }
    : (isResume
      ? { box: 'border-amber-200 bg-amber-50', text: 'text-amber-800' }
      : { box: 'border-emerald-200 bg-emerald-50', text: 'text-emerald-800' });
  const title = isStop ? 'توقف الإعلان' : (isResume ? 'عاد للعمل' : 'إطلاق إعلان جديد');
  const primary = [];
  if (isStop && e.period_start) {
    primary.push(`كان شغالاً من ${_actDate(e.period_start)} إلى ${_actDate(e.period_end)} (${e.period_days || 0} يوم) ثم توقف.`);
  } else if (isResume) {
    primary.push(`كان متوقفاً${d.previous_stopped_at ? ' منذ ' + _actDate(d.previous_stopped_at) : ''}` +
      `${d.downtime_days != null ? ' وعاد بعد ' + d.downtime_days + ' يوم' : ' وعاد للعمل'}.`);
  } else if (!isStop) {
    primary.push(`أُطلق الإعلان${d.start_date ? ' بتاريخ ' + _actDate(d.start_date) : ''}.`);
  }
  const notes = [];
  if (isStop) {
    if (e.stop_detected_at) notes.push('اكتُشف التوقف: ' + _actDate(e.stop_detected_at));
    if (d.last_seen_active) notes.push('آخر ظهور نشط: ' + _actDate(d.last_seen_active));
    if (d.days_active != null) notes.push('مدة التشغيل: ' + d.days_active + ' يوم');
  }
  if (d.relaunch_of) notes.push('بديل لإعلان توقف سابقاً: ' + d.relaunch_of +
    (d.previous_stopped_at ? ' (توقف: ' + _actDate(d.previous_stopped_at) + ')' : '') +
    (d.downtime_days != null ? ' — مدة التوقف ' + d.downtime_days + ' يوم' : ''));
  const body = String(e.body || '').slice(0, 150);
  const adUrl = 'https://www.facebook.com/ads/library/?id=' + encodeURIComponent(e.ad_id || '');
  return `<div class="border ${tone.box} rounded-xl p-3">
    <div class="flex items-center justify-between gap-2 flex-wrap">
      <span class="text-xs font-black ${tone.text}">${title}${d.relaunch_of ? ' · إعادة إطلاق' : ''}</span>
      <span class="text-[10px] text-slate-500 font-mono">${_actFmt(e.event_at)}</span>
    </div>
    <div class="text-[11px] text-slate-600 mt-1">${escT(e.page_name || '')}${e.store_domain ? ' · ' + escT(e.store_domain) : ''}</div>
    ${primary.length ? `<div class="text-[11.5px] font-bold text-slate-700 mt-1">${primary.map(escT).join(' ')}</div>` : ''}
    ${body ? `<div class="text-[11.5px] text-slate-700 mt-1 line-clamp-2">${escT(body)}</div>` : ''}
    ${notes.length ? `<div class="text-[11px] text-slate-600 mt-1">${notes.map(escT).join(' · ')}</div>` : ''}
    <div class="flex gap-3 mt-1.5 text-[11px] font-bold">
      ${e.ad_id ? `<a href="${adUrl}" target="_blank" rel="noopener" class="text-blue-700 hover:underline">فتح الإعلان</a>` : ''}
      ${e.link_url ? `<a href="${escT(e.link_url)}" target="_blank" rel="noopener" class="text-slate-600 hover:underline">رابط المنتج/المتجر</a>` : ''}
    </div>
  </div>`;
}
// ── Written report: what the advertiser did, product by product ──
function _actShort(d) {
  const x = new Date(String(d || '').slice(0, 10) + 'T00:00:00');
  return isNaN(x) ? '—' : `${String(x.getDate()).padStart(2, '0')}/${String(x.getMonth() + 1).padStart(2, '0')}/${x.getFullYear()}`;
}
function _actProductName(a) {
  try {
    const u = new URL(a.link_url);
    const path = decodeURIComponent(u.pathname).replace(/\/+$/, '').split('/').pop();
    if (path) return path.replace(/[-_]+/g, ' ').slice(0, 60);
  } catch (_e) { /* no link */ }
  return a.store_domain || 'منتج بدون رابط';
}
function _actReportHtml(ads) {
  if (!ads.length) return '<div class="text-[12px] text-slate-500 font-semibold">لا يوجد نشاط مسجل بعد.</div>';
  // Every running period of every ad, grouped by product.
  const prods = {};
  ads.forEach(a => {
    const key = a.product_key || a.link_url || a.ad_id;
    const pr = prods[key] = prods[key] || {name: _actProductName(a), link: a.link_url, runs: [], ads: new Set()};
    pr.ads.add(a.ad_id);
    (a.periods || []).forEach(p => pr.runs.push({a, p, st: String(p.start || '').slice(0, 10)}));
  });
  const list = Object.values(prods).filter(p => p.runs.length);
  list.forEach(p => {
    p.runs.sort((x, y) => x.st.localeCompare(y.st));
    p.last = p.runs.reduce((m, r) => (r.p.open ? '9999' : String(r.p.end || '').slice(0, 10)) > m ? (r.p.open ? '9999' : String(r.p.end || '').slice(0, 10)) : m, '');
    p.active = p.runs.some(r => r.p.open);
  });
  list.sort((a, b) => (b.active - a.active) || b.last.localeCompare(a.last));

  const since = new Date(); since.setDate(since.getDate() - 30);
  const s30 = since.toISOString().slice(0, 10);
  const runs = list.flatMap(p => p.runs);
  const launched30 = runs.filter(r => r.st >= s30).length;
  const stopped30 = runs.filter(r => !r.p.open && String(r.p.end || '').slice(0, 10) >= s30).length;
  const head = `<div class="text-[12.5px] text-slate-700 font-semibold leading-relaxed rounded-xl bg-slate-50 border border-slate-200 p-3">
      خلال آخر 30 يوماً: أطلق <b class="num">${launched30}</b> إعلاناً وأوقف <b class="num">${stopped30}</b>.
      يعمل الآن على <b class="num">${list.filter(p => p.active).length}</b> منتج من أصل <b class="num">${list.length}</b>.</div>`;

  const blocks = list.slice(0, 30).map(p => {
    let prevEnd = null;
    const lines = p.runs.map((r, i) => {
      const body = String(r.a.body || '').replace(/\s+/g, ' ').trim().slice(0, 70);
      const gap = (prevEnd && r.st > prevEnd)
        ? Math.round((new Date(r.st) - new Date(prevEnd)) / 864e5) : null;
      if (!r.p.open) {
        const e = String(r.p.end || '').slice(0, 10);
        if (!prevEnd || e > prevEnd) prevEnd = e;
      } else prevEnd = '9999';
      const verb = i === 0 ? 'أطلق إعلاناً' : (gap && gap >= 3 ? `بعد <b class="num">${gap}</b> يوم توقف، أطلق إعلاناً جديداً` : 'أطلق إعلاناً آخر');
      const run = r.p.open
        ? `<span class="text-emerald-700 font-bold">ما زال يعمل منذ <b class="num">${r.p.days || 1}</b> يوم</span>`
        : `اشتغل <b class="num">${r.p.days || 1}</b> يوم ثم <span class="text-rose-700 font-bold">توقف في ${_actShort(r.p.end)}</span>`;
      return `<li class="leading-relaxed"><span class="num text-slate-500">${_actShort(r.st)}</span> — ${verb}${body ? ` «${escT(body)}${(r.a.body || '').length > 70 ? '…' : ''}»` : ''} — ${run}.</li>`;
    }).join('');
    const timeline = typeof adTimelineHtml === 'function'
      ? adTimelineHtml(p.runs.map(r => ({start_date: r.st, days_active: r.p.days || 1, is_active: !!r.p.open}))) : '';
    return `<div class="rounded-xl border ${p.active ? 'border-emerald-200' : 'border-slate-200'} p-3 space-y-2">
        <div class="flex items-center justify-between gap-2 flex-wrap">
          <div class="font-bold text-[#102a56] text-[13px]">${p.active ? '🟢' : '⚫'} ${escT(p.name)}</div>
          <div class="text-[10.5px] text-slate-500 font-bold"><b class="num">${p.ads.size}</b> إعلان · <b class="num">${p.runs.length}</b> فترة تشغيل
            ${p.link ? ` · <a href="${escT(p.link)}" target="_blank" rel="noopener" class="text-blue-700 hover:underline">رابط المنتج</a>` : ''}</div>
        </div>
        <ol class="text-[12px] text-slate-700 space-y-1 list-none">${lines}</ol>
        ${timeline}
      </div>`;
  }).join('');
  return head + blocks + (list.length > 30 ? `<div class="text-[11px] text-slate-400">+${list.length - 30} منتج آخر في القائمة أدناه.</div>` : '');
}

async function openActivity(url, title) {
  const modal = document.getElementById('activity-modal');
  document.getElementById('activity-modal-title').innerText = title;
  document.getElementById('activity-summary').innerHTML = '';
  document.getElementById('activity-report').innerHTML =
    '<div class="py-4 text-center text-slate-500 font-bold text-sm">… جاري التحميل</div>';
  document.getElementById('activity-ads').innerHTML =
    '<div class="py-6 text-center text-slate-500 font-bold text-sm">… جاري التحميل</div>';
  document.getElementById('activity-timeline').innerHTML =
    '<div class="py-10 text-center text-slate-500 font-bold text-sm">… جاري التحميل</div>';
  modal.classList.remove('hidden');
  modal.classList.add('flex');
  try {
    const r = await fetch(url);
    const d = await r.json();
    if (!r.ok) throw new Error(d.error || 'تعذر التحميل');
    const s = d.summary || {};
    document.getElementById('activity-summary').innerHTML =
      _actChip('نشط الآن', s.active_ads, 'border-emerald-200 bg-emerald-50 text-emerald-800') +
      _actChip('متوقف', s.stopped_ads, 'border-rose-200 bg-rose-50 text-rose-800') +
      _actChip('إطلاق 7 أيام', s.launched_7d, 'border-sky-200 bg-sky-50 text-sky-800') +
      _actChip('توقف 7 أيام', s.stopped_7d, 'border-amber-200 bg-amber-50 text-amber-800') +
      _actChip('عاد للعمل 7 أيام', s.resumed_7d, 'border-slate-200 bg-slate-50 text-slate-700');
    const ads = d.ads || [];
    document.getElementById('activity-report').innerHTML = _actReportHtml(ads);
    document.getElementById('activity-ads').innerHTML = ads.length
      ? ads.map(_actAdRow).join('')
      : '<div class="py-6 text-center text-slate-500 font-bold text-sm">لا توجد إعلانات مسجلة بعد.</div>';
    const events = (d.events || []).map(e => ({ t: e.event_at, kind: 'event', e }));
    const scans = (d.scans || []).map(x => ({ t: x.captured_at, kind: 'scan', s: x }));
    const items = events.concat(scans).sort((a, b) => String(b.t || '').localeCompare(String(a.t || '')));
    const box = document.getElementById('activity-timeline');
    if (!items.length) {
      box.innerHTML = '<div class="py-10 text-center text-slate-500 font-bold text-sm">لا يوجد سجل بعد. سيظهر هنا أول إطلاق/توقف بعد الفحص القادم.</div>';
      return;
    }
    box.innerHTML = items.map(x => x.kind === 'event'
      ? _actEvent(x.e)
      : `<div class="flex items-center justify-between gap-2 text-[11px] text-slate-500 border border-slate-200 rounded-lg px-3 py-1.5 bg-white">
           <span>فحص: <b class="num text-slate-700">${x.s.active_ads_count || 0}</b> نشط من <b class="num">${x.s.total_ads_count || 0}</b></span>
           <span class="font-mono">${_actFmt(x.s.captured_at)}</span>
         </div>`).join('');
  } catch (e) {
    const msg = '<div class="py-10 text-center text-rose-600 font-bold text-sm">' + escT(e.message || 'تعذر تحميل السجل') + '</div>';
    document.getElementById('activity-report').innerHTML = msg;
    document.getElementById('activity-ads').innerHTML = msg;
    document.getElementById('activity-timeline').innerHTML = msg;
  }
}

// ── Phase 6: Simplified Competitors UI ────────────────────────────────
function setCompetitorsMode(mode) {
  compMode = mode === 'followed' ? 'followed' : 'stores';
  document.getElementById('comp-stores-panel')?.classList.toggle('hidden', compMode !== 'stores');
  document.getElementById('comp-followed-panel')?.classList.toggle('hidden', compMode !== 'followed');
  document.getElementById('comp-days-seg')?.classList.toggle('hidden', compMode !== 'stores');
  document.getElementById('comp-mode-stores')?.classList.toggle('on', compMode === 'stores');
  document.getElementById('comp-mode-followed')?.classList.toggle('on', compMode === 'followed');
  if (compMode === 'stores' && !compStoresAll.length) loadCompetitorStores();
}

function setCompetitorsDays(days) {
  compDays = [7, 30, 90].includes(Number(days)) ? Number(days) : 30;
  document.querySelectorAll('#comp-days-seg button[data-days]').forEach(btn => {
    btn.classList.toggle('on', Number(btn.dataset.days) === compDays);
  });
  loadCompetitorStores();
  if (compActiveDomain) openCompetitorProfile(compActiveDomain, false);
}

function scheduleCompetitorsReload() {
  clearTimeout(_compSearchTimer);
  _compSearchTimer = setTimeout(() => loadCompetitorStores(), 220);
}

function _compStatusBadge(code) {
  if (code === 'fast_growing') return '<span class="v g">يكبر بسرعة</span>';
  if (code === 'growing') return '<span class="v g">يكبر</span>';
  if (code === 'new') return '<span class="v a">جديد</span>';
  if (code === 'falling') return '<span class="v r">يطيح</span>';
  return '<span class="v b">مستقر</span>';
}

function _compSparkColor(code) {
  if (code === 'fast_growing' || code === 'growing') return '#1f9d55';
  if (code === 'new') return '#ee6b2d';
  if (code === 'falling') return '#d6453d';
  return '#2f6fde';
}

function _compSummaryHtml(s) {
  const hero = s.hero_title ? escT(s.hero_title.slice(0, 34)) : '';
  const prods = Number(s.products_count || 1);
  const act = Number(s.active_ads || 0);
  const days = Math.max(1, Number(s.max_days || 1));
  const newP = Number(s.new_ads_period || 0);

  if (s.status === 'falling') {
    if (act === 0) return 'حبس كل الإعلانات — <b>ما تقلدوش</b> حالياً.';
    return `حبس أغلب الإعلانات (بقي <b>${act} نشط</b>) — ما تقلدوش حالياً.`;
  }
  if (s.status === 'new') {
    return hero
      ? `متجر عمرو <b>${days} يوم</b>، دخل بقوة على <b>${hero}</b>.`
      : `متجر جديد عمرو <b>${days} يوم</b>، بدأ بـ <b>${act} إعلان</b> نشط.`;
  }
  if (s.status === 'fast_growing' || s.status === 'growing') {
    if (hero && prods <= 2) return `يركز على <b>${hero}</b> — ${act} إعلان نشط (+${Math.max(0, Number(s.growth_pct || 0))}%).`;
    if (newP >= 3) return `يجرب <b>${newP} إعلانات جديدة</b> في ${compDays} يوم عبر ${prods} منتجات.`;
    return hero
      ? `يركز على <b>${hero}</b> عبر ${act} إعلان نشط.`
      : `يكبر بـ <b>${act} إعلان نشط</b> على ${prods} منتجات.`;
  }
  if (prods >= 2 && days >= 14) {
    return `نفس <b>${prods} منتجات</b> منذ ${days} يوم — رابح ومستقر.`;
  }
  return hero
    ? `شغّال على <b>${hero}</b> منذ ${days} يوم (${act} إعلان نشط).`
    : `شغّال على <b>${prods} منتج</b> منذ ${days} يوم (${act} إعلان نشط).`;
}

async function loadCompetitorStores() {
  const body = document.getElementById('comp-stores-body');
  if (!body) return;
  const search = (document.getElementById('comp-search')?.value || '').trim();
  const niche = (document.getElementById('comp-niche-filter')?.value || '').trim();
  const status = (document.getElementById('comp-status-filter')?.value || '').trim();
  const qs = new URLSearchParams({ days: String(compDays), search, niche, status });
  const adm = adminUserParam('&');
  try {
    const r = await fetch('/api/competitors/stores?' + qs.toString() + adm, { credentials: 'same-origin' });
    const d = await r.json();
    compStoresAll = d.stores || [];
    const sc = document.getElementById('comp-stores-count');
    if (sc) sc.textContent = compStoresAll.length;

    // Populate niche dropdown once / keep current selection
    const nSel = document.getElementById('comp-niche-filter');
    if (nSel && Array.isArray(d.niches)) {
      const cur = nSel.value;
      const opts = ['<option value="">📦 الفئة: الكل</option>'].concat(
        d.niches.map(n => `<option value="${escT(n.slug)}">${escT(n.name)}</option>`)
      );
      nSel.innerHTML = opts.join('');
      if (cur) nSel.value = cur;
    }

    if (!compStoresAll.length) {
      body.innerHTML = '<div class="p-8 text-center text-sm text-muted font-semibold">لا توجد متاجر مطابقة لهذا الفلتر. جرّب توسيع البحث أو اسحب إعلانات جديدة من مركز السحب.</div>';
      document.getElementById('comp-profile-wrap')?.classList.add('hidden');
      return;
    }

    body.innerHTML = compStoresAll.map((s, idx) => {
      const col = COMP_COLORS[idx % COMP_COLORS.length];
      const init = (s.store_domain || s.page_name || 'M').replace(/^www\./, '').charAt(0).toUpperCase() || 'M';
      const sparkColor = _compSparkColor(s.status);
      const sparkHtml = (window.AdsUI && Array.isArray(s.spark) && s.spark.length >= 2)
        ? window.AdsUI.sparkline(s.spark, sparkColor)
        : '';
      const pct = Number(s.growth_pct || 0);
      const pctCls = s.status === 'falling' ? 'text-rose-600' : (pct > 0 || s.status === 'new' ? 'text-[#1f9d55]' : 'text-muted');
      const pctText = s.status === 'new' ? 'جديد' : `${pct > 0 ? '+' : ''}${pct}%`;
      const isSel = compActiveDomain && compActiveDomain === s.store_domain;
      const subLabel = s.niche_name || (s.page_name && s.page_name !== s.store_domain ? s.page_name : `${s.products_count || 1} منتج`);

      return `<div class="comp-row ${isSel ? 'selected' : ''}" data-domain="${escT(s.store_domain)}">
        <div class="comp-who">
          <div class="lg" style="background:${col}">${escT(init)}</div>
          <div class="min-w-0">
            <div class="flex items-center gap-1.5">
              <b class="text-sm text-ink truncate" dir="ltr">${escT(s.store_domain)}</b>
              ${s.tracked ? '<span class="text-[10px] px-1.5 py-0.5 rounded-full bg-brand-soft text-brand-ink font-bold shrink-0" title="متابَع تلقائياً">🔔</span>' : ''}
            </div>
            <small class="text-xs text-muted block truncate">${escT(subLabel)}</small>
          </div>
        </div>
        <div>${_compStatusBadge(s.status)}</div>
        <b class="text-sm text-ink num comp-col-ads">${Number(s.active_ads || 0)}</b>
        <div class="comp-col-trend flex items-center gap-2">
          <div class="flex-1 min-w-0">${sparkHtml}</div>
          <span class="text-xs font-bold num shrink-0 ${pctCls}">${escT(pctText)}</span>
        </div>
        <span class="comp-say">${_compSummaryHtml(s)}</span>
        <button type="button" class="comp-go" data-domain="${escT(s.store_domain)}" onclick="openCompetitorProfile(this.dataset.domain, true)">افتح ←</button>
      </div>`;
    }).join('');

    const tbl = document.getElementById('comp-stores-table');
    if (tbl && window.AdsUI && typeof window.AdsUI.drawSparks === 'function') {
      window.AdsUI.drawSparks(tbl);
    }

    // Auto-open the currently selected store or the top store so the profile preview is immediately visible
    const targetDom = (compActiveDomain && compStoresAll.some(x => x.store_domain === compActiveDomain))
      ? compActiveDomain
      : compStoresAll[0].store_domain;
    if (targetDom) openCompetitorProfile(targetDom, false);
  } catch (_e) {
    body.innerHTML = '<div class="p-8 text-center text-sm text-rose-600 font-semibold">تعذر تحميل قائمة المنافسين.</div>';
  }
}

function _formatCadence(hours) {
  if (hours == null || !Number.isFinite(Number(hours))) return '—';
  const h = Number(hours);
  if (h < 24) return `${Math.max(1, Math.round(h))} ساعات`;
  const d = Math.round(h / 24);
  if (d === 1) return 'يوم واحد';
  if (d === 2) return 'يومين';
  return `${d} أيام`;
}

function _compFeaturedRow(ad, badgeText, badgeTone) {
  if (!ad) return '';
  if (typeof adCache === 'object' && adCache) adCache[String(ad.ad_id)] = ad;
  const title = (typeof productTitleFromAd === 'function') ? productTitleFromAd(ad) : (ad.body || ad.page_name || 'منتج').slice(0, 48);
  const g = ad.group || {};
  const days = Math.max(Number(ad.days_active || 1), Number(g.max_days || 0));
  const cnt = Number(g.count || 1);
  const img = ad.preview_image_url
    ? `<img src="${escT(ad.preview_image_url)}" alt="" loading="lazy">`
    : (badgeTone === 'g' ? '🏆' : (badgeTone === 'b' ? '🔁' : (badgeTone === 'r' ? '⏹' : '📦')));
  const meta = badgeTone === 'r'
    ? `جرّبو ${days} يوم وتوقف (${cnt} إعلان)`
    : (badgeTone === 'b' ? `رجع بعد توقف · ${cnt} إعلان` : `${days} يوم · ${cnt} إعلان`);
  return `<button type="button" class="comp-hero-prod" data-ad-id="${escT(ad.ad_id)}" onclick="openAdDetails(this.dataset.adId)">
    <div class="ic">${img}</div>
    <div class="min-w-0 flex-1">
      <b class="text-sm text-ink block truncate">${escT(title)}</b>
      <div class="text-xs text-muted mt-0.5">${escT(meta)}</div>
    </div>
    <span class="v ${badgeTone} shrink-0">${escT(badgeText)}</span>
  </button>`;
}

async function openCompetitorProfile(domain, shouldScroll) {
  const dom = String(domain || '').trim().toLowerCase();
  if (!dom) return;
  compActiveDomain = dom;

  // Highlight selected row in table
  document.querySelectorAll('#comp-stores-body .comp-row').forEach(row => {
    row.classList.toggle('selected', row.dataset.domain === dom);
  });

  const wrap = document.getElementById('comp-profile-wrap');
  if (!wrap) return;
  wrap.classList.remove('hidden');
  document.getElementById('comp-prof-name').textContent = dom;
  document.getElementById('comp-prof-page').textContent = '';

  const adm = adminUserParam('&');
  try {
    const r = await fetch(`/api/competitors/store?domain=${encodeURIComponent(dom)}&days=${compDays}${adm}`, { credentials: 'same-origin' });
    if (!r.ok) return;
    const p = await r.json();
    compActiveProfile = p;

    document.getElementById('comp-prof-name').textContent = p.store_domain || dom;
    const pgEl = document.getElementById('comp-prof-page');
    if (pgEl) pgEl.textContent = (p.page_name && p.page_name !== p.store_domain) ? `(${p.page_name})` : '';

    // Watch button state
    const wBtn = document.getElementById('comp-prof-watch-btn');
    if (wBtn) {
      if (p.tracked) {
        wBtn.textContent = '✓ مراقَب تلقائياً';
        wBtn.className = 'px-3.5 py-2 rounded-xl border border-emerald-200 bg-emerald-50 text-emerald-700 text-xs font-bold transition';
      } else {
        wBtn.textContent = '🔔 راقب هذا المتجر';
        wBtn.className = 'px-3.5 py-2 rounded-xl border border-line bg-white hover:border-brand text-xs font-bold text-ink transition';
      }
    }
    if (typeof applyAdminVisibility === 'function') applyAdminVisibility();

    // 4 KPIs
    const k = p.kpis || {};
    const lastDays = k.last_launch_days_ago;
    const lastLabel = lastDays === 0 ? 'آخر إعلان: اليوم'
      : (lastDays === 1 ? 'آخر إعلان: أمس'
        : (lastDays != null ? `آخر إعلان: قبل ${lastDays} يوم` : '—'));
    const kpiBox = document.getElementById('comp-prof-kpis');
    if (kpiBox && window.AdsUI && typeof window.AdsUI.kpiCard === 'function') {
      kpiBox.innerHTML = [
        window.AdsUI.kpiCard({
          label: 'إعلانات نشطة',
          value: fmtNum(k.active_ads),
          delta: k.new_ads_7d > 0 ? `▲ ${fmtNum(k.new_ads_7d)} في 7 أيام` : `من أصل ${fmtNum(k.total_ads)} إعلان`,
          deltaTone: k.new_ads_7d > 0 ? 'up' : 'neutral',
        }),
        window.AdsUI.kpiCard({
          label: 'منتجات يبيعها',
          value: fmtNum(k.products_count),
          delta: k.winning_products_count > 0 ? `${fmtNum(k.winning_products_count)} منها رابحة` : 'كلها قيد المتابعة',
          deltaTone: k.winning_products_count > 0 ? 'up' : 'neutral',
        }),
        window.AdsUI.kpiCard({
          label: `إعلانات جديدة / ${p.days || compDays} يوم`,
          value: fmtNum(k.new_ads_period),
          delta: k.new_ads_period >= 5 ? 'يجدد بزاف = يختبر' : 'وتيرة هادئة',
          deltaTone: 'neutral',
        }),
        window.AdsUI.kpiCard({
          label: 'ينشر كل',
          value: _formatCadence(k.cadence_hours),
          delta: lastLabel,
          deltaTone: 'neutral',
        }),
      ].join('');
    }

    // Activity chart
    const tl = p.timeline || {};
    const pts = tl.points || [];
    const dates = tl.dates || [];
    const chartEl = document.getElementById('comp-prof-chart');
    const axisEl = document.getElementById('comp-prof-chart-axis');
    const metaEl = document.getElementById('comp-prof-chart-meta');
    if (metaEl) metaEl.textContent = `الذروة: ${fmtNum(tl.max_active || 0)} إعلان نشط · آخر ${p.days || compDays} يوم`;
    if (chartEl) {
      chartEl.innerHTML = pts.length >= 2
        ? `<svg class="spark" style="height:150px" data-pts="${escT(pts.join(','))}" data-color="#ee6b2d"></svg>`
        : '<div class="py-12 text-center text-xs text-muted">لا توجد بيانات كافية لرسم المنحنى بعد.</div>';
    }
    if (axisEl) {
      const d0 = dates[0] || '';
      const dMid = dates[Math.floor(dates.length / 2)] || '';
      const dEnd = dates[dates.length - 1] || '';
      axisEl.innerHTML = dates.length >= 2
        ? `<span>${escT(d0)}</span><span>${escT(dMid)}</span><span>${escT(dEnd)}</span>`
        : '';
    }

    // Featured products: Hero, Comeback, Failed (+ other products if comeback/failed absent)
    const f = p.featured || {};
    const prodBox = document.getElementById('comp-prof-products');
    if (prodBox) {
      const rows = [];
      if (f.hero) rows.push(_compFeaturedRow(f.hero, 'البطل', 'g'));
      if (f.comeback) rows.push(_compFeaturedRow(f.comeback, 'رجع', 'b'));
      if (f.failed) rows.push(_compFeaturedRow(f.failed, 'فشل', 'r'));
      if (rows.length < 3 && Array.isArray(f.others)) {
        f.others.slice(0, 3 - rows.length).forEach(o => {
          const code = (o.group && o.group.state && o.group.state.code) || '';
          const v = (window.AdsUI && window.AdsUI.verdictInfo) ? window.AdsUI.verdictInfo(code) : { tone: 'a', label: 'شغّال' };
          rows.push(_compFeaturedRow(o, v.label, v.tone));
        });
      }
      if (!f.comeback && !f.failed && rows.length <= 1) {
        rows.push('<div class="text-xs text-muted pt-3 border-t border-dashed border-line">لا توجد منتجات راجعة أو فاشلة مسجلة لهذا المتجر بعد.</div>');
      }
      prodBox.innerHTML = rows.length
        ? rows.join('')
        : '<div class="py-6 text-center text-xs text-muted">لا توجد منتجات مسجلة لهذا المتجر بعد.</div>';
    }

    if (window.AdsUI && typeof window.AdsUI.drawSparks === 'function') {
      window.AdsUI.drawSparks(wrap);
    }
    if (shouldScroll) {
      wrap.scrollIntoView({ behavior: 'smooth', block: 'start' });
    }
  } catch (_e) {}
}

async function watchActiveCompetitor() {
  if (!compActiveProfile || !compActiveProfile.store_domain) return;
  if (compActiveProfile.tracked) {
    setCompetitorsMode('followed');
    return;
  }
  const dom = compActiveProfile.store_domain;
  const label = compActiveProfile.page_name && compActiveProfile.page_name !== dom
    ? `${compActiveProfile.page_name} (${dom})` : dom;
  const r = await fetch('/api/targets', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({
      type: 'domain',
      target_value: dom,
      label: label.slice(0, 110),
      interval_hours: 12,
      country: 'DZ',
      skip_initial_scan: true,
    }),
  });
  const d = await r.json().catch(() => ({}));
  if (!r.ok || !d.ok) {
    alert(d.error || 'تعذرت إضافة المتجر للمتابعة التلقائية');
    return;
  }
  compActiveProfile.tracked = true;
  compActiveProfile.target_id = d.target_id;
  await loadTargets();
  await openCompetitorProfile(dom, false);
}

function openActiveCompetitorBank() {
  if (!compActiveDomain) return;
  if (typeof openBankForStore === 'function') openBankForStore(compActiveDomain);
}

function scrapeActiveCompetitor() {
  if (!compActiveDomain) return;
  if (typeof showTab === 'function') showTab('jobs');
  const inp = document.getElementById('scrape-input');
  if (inp) {
    inp.value = compActiveDomain;
    inp.focus();
    if (typeof scheduleInspect === 'function') scheduleInspect();
  }
}

function openCompetitorStore(domain) {
  compActiveDomain = String(domain || '').trim().toLowerCase();
  compMode = 'stores';
  if (typeof showTab === 'function') showTab('targets');
  setCompetitorsMode('stores');
  if (compActiveDomain) {
    setTimeout(() => openCompetitorProfile(compActiveDomain, true), 150);
  }
}
