// Foreign market side tab: keyword-per-country and store scans + product analysis.
let GLOBAL_COUNTRIES = null;

async function loadGlobalCountries() {
  if (!GLOBAL_COUNTRIES) {
    const r = await fetch('/api/global/countries');
    const d = await r.json().catch(() => ({}));
    GLOBAL_COUNTRIES = d.countries || [];
  }
  const opts = GLOBAL_COUNTRIES.map(c => `<option value="${escT(c.code)}">${escT(c.name)} (${escT(c.code)})</option>`).join('');
  const add = document.getElementById('global-kw-country');
  if (add && !add.options.length) add.innerHTML = opts;
  const filt = document.getElementById('global-country-filter');
  if (filt && filt.options.length <= 1) filt.innerHTML = '<option value="">🌍 كل الدول</option>' + opts;
}

function globalCountryName(code) {
  const c = (GLOBAL_COUNTRIES || []).find(x => x.code === code);
  return c ? c.name : (code === 'ALL' ? 'كل الدول' : (code || ''));
}

async function loadGlobal() {
  await loadGlobalCountries();
  await loadGlobalTargets();
  await loadGlobalStores();
  await loadGlobalProducts();
}

async function loadGlobalTargets() {
  const r = await fetch('/api/global/targets');
  const d = await r.json();
  const rows = d.targets || [];
  const kwSel = document.getElementById('global-keyword-filter');
  if (kwSel) {
    const cur = kwSel.value;
    const kws = [...new Set(rows.filter(t => t.type === 'keyword').map(t => t.target_value))];
    kwSel.innerHTML = '<option value="">🔤 كل الكلمات</option>' + kws.map(k => `<option value="${escT(k)}">${escT(k)}</option>`).join('');
    if (cur && kws.includes(cur)) kwSel.value = cur;
  }
  const el = document.getElementById('global-targets-list');
  const counter = document.getElementById('global-targets-count');
  if (counter) counter.innerText = rows.length ? `(${rows.length})` : '';
  if (!rows.length) {
    el.innerHTML = '<tr><td colspan="5" class="py-8 text-center text-slate-500 font-bold">لا شيء بعد. أضف كلمة في دولة أو دومين متجر في الأعلى.</td></tr>';
    return;
  }
  el.innerHTML = rows.map(t => `
    <tr>
      <td class="py-3 px-5">
        <div class="font-bold text-[#102a56] text-sm">${t.type === 'keyword' ? '🔎 ' : '🏪 '}${escT(t.label || t.target_value)}</div>
        <div class="text-[11px] text-slate-500 font-mono">${escT(t.target_value)}${t.type === 'keyword' ? (Number(t.exact_phrase ?? 1) ? ' · 🎯 مطابق' : ' · 🔍 واسع') : ''}</div>
      </td>
      <td class="px-5 text-xs font-bold text-slate-700">${escT(globalCountryName(t.country))}</td>
      <td class="px-5 text-xs font-bold num">${t.ads_count || 0}</td>
      <td class="px-5 text-xs text-slate-500 font-mono">${t.last_scraped_at ? escT(String(t.last_scraped_at).slice(0, 16).replace('T', ' ')) : 'لم يُفحص بعد'}</td>
      <td class="px-5 text-center whitespace-nowrap">
        <button data-id="${Number(t.id)}" data-label="${escT(t.label || t.target_value)}" onclick="openGlobalActivityEl(this)" class="text-xs px-2.5 py-1 rounded-lg bg-white hover:bg-[#eef6ff] text-slate-700 border border-[#cfe0f5] font-bold transition">سجل النشاط</button>
        <button onclick="scanGlobalTarget(${Number(t.id)}, this)" class="text-xs px-2.5 py-1 rounded-lg bg-emerald-600 hover:bg-emerald-700 text-white font-bold transition">فحص الآن</button>
        <button onclick="delGlobalTarget(${Number(t.id)})" class="text-rose-600 hover:text-rose-700 text-xs px-2 font-bold" title="حذف">حذف</button>
      </td>
    </tr>`).join('');
}

async function loadGlobalStores() {
  const sel = document.getElementById('global-store-filter');
  if (!sel) return;
  const current = sel.value;
  const r = await fetch('/api/global/stores');
  const d = await r.json();
  const stores = d.stores || [];
  sel.innerHTML = '<option value="">كل المتاجر</option>' + stores.map(s =>
    `<option value="${escT(s.store_domain)}">${escT(s.store_domain)} (${s.total_ads || 0})</option>`).join('');
  if (current && stores.some(s => s.store_domain === current)) sel.value = current;
}

// Foreign products as cards, like the Algerian bank: one card per product.
const GLOBAL_PAGE = 60;
let globalOffset = 0;
let globalTotal = 0;

const GLOBAL_STRIP = [
  ['', '🧭 الكل', 'all'],
  ['comeback,scaling,winner|none', '✨ فرص (قوي + غير موجود في الجزائر)', 'opportunity'],
  ['comeback,scaling,winner', '⭐ الأقوى', null],
  ['comeback', '🔁 عاد بعد التوقف', 'comeback'],
  ['scaling', '🔥 يسكايل', 'scaling'],
  ['winner', '✅ رابح مستمر', 'winner'],
  ['passed', '🌱 نجح في التست', 'passed'],
  ['testing', '🧪 تست', 'testing'],
];

function renderGlobalStateStrip(counts) {
  const el = document.getElementById('global-state-strip');
  if (!el || !counts) return;
  const st = (document.getElementById('global-state-filter') || {}).value || '';
  const dzv = (document.getElementById('global-dz-filter') || {}).value || '';
  const cur = dzv ? `${st}|${dzv}` : st;
  const strong = (counts.comeback || 0) + (counts.scaling || 0) + (counts.winner || 0);
  el.innerHTML = GLOBAL_STRIP.map(([val, label, key]) => {
    const n = key ? (counts[key] || 0) : strong;
    const on = val === cur;
    return `<button type="button" data-state="${escT(val)}" onclick="setGlobalState(this.dataset.state)"
      class="px-3 py-1.5 rounded-xl text-xs font-bold border transition ${on ? 'bg-[#174ea6] text-white border-[#174ea6]' : 'bg-white text-slate-700 border-[#cfe0f5] hover:bg-[#eef6ff]'} ${!n && val ? 'opacity-50' : ''}">
      ${escT(label)} <span class="num ${on ? 'text-white' : 'text-[#174ea6]'}">${n}</span></button>`;
  }).join('');
}

function setGlobalState(val) {
  const [state, dz] = String(val || '').split('|');
  const sel = document.getElementById('global-state-filter');
  if (sel) sel.value = state || '';
  const dzSel = document.getElementById('global-dz-filter');
  if (dzSel) dzSel.value = dz || '';
  loadGlobalProducts();
}

// "Is it in Algeria?" chip: filled by the background check (dz_match.py).
function globalDzChip(p) {
  const m = p.dz;
  const base = 'px-2.5 py-1 rounded-lg';
  if (!m || m.pending) return `<span class="${base} bg-slate-100 text-slate-500" title="يُفحص تلقائياً في الخلفية بالذكاء الاصطناعي">🇩🇿 ⏳ يُفحص…</span>`;
  if (m.failed) return `<span class="${base} bg-slate-100 text-slate-500" title="تعذّر على الذكاء الاصطناعي تسمية المنتج">🇩🇿 ؟</span>`;
  const tip = escT(`${m.name ? m.name + ' — ' : ''}بحثنا في بنك الجزائر عن: ${(m.terms || []).join('، ')}`
    + ((m.examples || []).length ? `\nمتاجر: ${m.examples.join('، ')}` : ''));
  const term = escT((m.terms || [])[0] || '');
  if (m.stores == null) return `<span class="${base} bg-slate-100 text-slate-500" title="${tip}">🇩🇿 ⏳ يُعدّ…</span>`;
  if (Number(m.stores) === 0) return `<span class="${base} bg-emerald-600 text-white" title="${tip}">🇩🇿 غير موجود في الجزائر ✨</span>`;
  const tone = Number(m.stores) <= 2 ? 'bg-amber-100 text-amber-800' : 'bg-rose-100 text-rose-700';
  return `<button type="button" data-term="${term}" onclick="showInDz(this.dataset.term)" class="${base} ${tone} hover:underline" title="${tip}">🇩🇿 عند ${Number(m.stores)} ${Number(m.stores) === 1 ? 'متجر' : 'متاجر'}</button>`;
}

function showInDz(term) {
  if (!term) return;
  showTab('ads');
  const box = document.getElementById('search');
  if (box) box.value = term;
  loadAds();
}

function countryFlag(code) {
  const c = String(code || '').toUpperCase();
  if (!/^[A-Z]{2}$/.test(c)) return '🌍';
  return String.fromCodePoint(...[...c].map(ch => 127397 + ch.charCodeAt(0)));
}

function globalCardHtml(p) {
  const g = p.group || {};
  const h = p.hunter || null;
  const score = h ? h.score : (p.hunter_score || 0);
  const active = (g.active || 0) > 0;
  const days = Math.max(g.max_days || 0, p.days_active || 0, 1);
  const stoppedAgo = active ? null : daysSince(g.last_stopped || p.stopped_at || p.last_seen_active);
  const status = active ? `🟢 يعمل منذ ${arDays(days)}`
    : (stoppedAgo === null ? '⏸ متوقف' : stoppedAgo === 0 ? '⏸ متوقف اليوم' : `⏸ متوقف منذ ${arDays(stoppedAgo)}`);
  const img = p.preview_image_url ? escT(p.preview_image_url) : '';
  const video = cardVideoSrc(p);
  const link = safeUrl(p.link_url);
  const title = escT((p.page_name || '') + ' — ' + (g.count || 1) + ' إعلان لنفس المنتج');
  const kws = (p.keywords || []).slice(0, 2).map(k => `<span class="px-2 py-0.5 rounded-md bg-slate-100 text-slate-600">🔎 ${escT(k)}</span>`).join('');
  const scoreTone = score >= 70 ? 'bg-emerald-100 text-emerald-800' : (score >= 40 ? 'bg-amber-100 text-amber-800' : 'bg-slate-100 text-slate-600');
  const stat = (n, label, cls = 'text-[#102a56]') => `
    <div class="flex-1 rounded-xl bg-[#f6f9fe] py-2 text-center">
      <div class="num font-bold text-base ${cls}">${n}</div>
      <div class="text-[10.5px] text-slate-500 font-semibold">${label}</div>
    </div>`;
  const iconBtn = 'w-10 h-10 shrink-0 flex items-center justify-center rounded-xl border border-[#d7e3f4] text-[#174ea6] hover:bg-[#eef5ff] transition';
  return `
  <article class="bg-white border border-[#d7e3f4] rounded-2xl overflow-hidden flex flex-col h-full shadow-[0_6px_18px_rgba(23,43,77,0.05)] hover:shadow-lg hover:-translate-y-0.5 transition duration-200">
    <div class="relative w-full aspect-[16/10] shrink-0 overflow-hidden bg-[#eef3f9]">
      ${img ? `<img src="${img}" alt="" loading="lazy" decoding="async" class="absolute inset-0 w-full h-full object-cover" onerror="this.remove()">` : ''}
      ${video ? `<button type="button" data-src="${video}" onclick="playCardVideo(this)" title="تشغيل الفيديو" class="absolute inset-0 flex items-center justify-center group">
          <span class="w-14 h-14 rounded-full bg-black/55 group-hover:bg-black/75 text-white flex items-center justify-center text-2xl shadow-lg transition">▶</span></button>` : ''}
      <span class="absolute top-2.5 right-2.5 px-2.5 py-0.5 rounded-full text-[11px] font-bold shadow-sm pointer-events-none ${active ? 'bg-emerald-600 text-white' : 'bg-slate-700 text-white'}">${status}</span>
      <span class="absolute top-2.5 left-2.5 px-2.5 py-0.5 rounded-full bg-white/95 text-[#102a56] text-[11px] font-bold shadow-sm pointer-events-none">${countryFlag(p.country)} ${escT(globalCountryName(p.country))}</span>
    </div>
    <div class="p-4 flex flex-col gap-2.5 flex-1">
      <div class="min-w-0">
        <h3 class="font-bold text-[14.5px] text-[#102a56] truncate" title="${escT(p.page_name || '')}">${escT(p.page_name || 'صفحة غير معروفة')}</h3>
        <div class="text-[11.5px] text-slate-500 font-mono truncate mt-0.5" dir="ltr" style="text-align:right">${escT(p.store_domain || '')}</div>
      </div>
      ${p.dz && p.dz.name ? `<div class="text-[13px] font-bold text-slate-800 truncate" title="اسم المنتج (ذكاء اصطناعي)">📦 ${escT(p.dz.name)}</div>` : ''}
      <div class="flex items-center gap-2 flex-wrap text-[11.5px] font-bold">
        ${stateChipHtml(p)}
        <span class="px-2.5 py-1 rounded-lg ${scoreTone}" title="قوة المنتج من 100">💪 ${score}</span>
        ${globalDzChip(p)}
      </div>
      <div class="flex gap-2">
        ${stat(g.count || 1, 'إعلانات')}
        ${stat(g.active || 0, 'نشط', 'text-emerald-700')}
        ${stat(g.texts || 1, 'كرياتيف')}
      </div>
      ${p.body ? `<p class="text-[12.5px] text-slate-600 leading-relaxed line-clamp-2">${escT(String(p.body).slice(0, 220))}</p>` : ''}
      <div class="flex items-center gap-2 flex-wrap text-[11px] text-slate-500">
        ${g.first_launch ? `<span title="أول إطلاق">📅 ${escT(fmtDayAr(g.first_launch))}</span>` : ''}
        ${g.last_launch && g.last_launch !== g.first_launch ? `<span title="آخر إعلان جديد">🆕 ${escT(fmtDayAr(g.last_launch))}</span>` : ''}
        ${kws}
      </div>
      <div class="mt-auto pt-1.5 flex items-center gap-2">
        <button type="button" data-key="${escT(g.key || '')}" data-title="${title}" onclick="openGroupModal(this.dataset.key, this.dataset.title, 'global')"
          class="flex-1 h-10 rounded-xl bg-[#174EA6] hover:bg-[#123E85] text-white font-bold text-xs transition">عرض الإعلانات (${g.count || 1})</button>
        ${typeof winStarHtml === 'function' ? winStarHtml(p, iconBtn) : ''}
        ${link ? `<a href="${link}" target="_blank" rel="noopener" class="${iconBtn}" title="فتح صفحة المنتج">🛒</a>` : ''}
        <a href="https://www.facebook.com/ads/library/?id=${encodeURIComponent(p.ad_id || '')}" target="_blank" rel="noopener" class="${iconBtn} text-[11px] font-bold" title="مكتبة إعلانات Meta">Meta</a>
      </div>
    </div>
  </article>`;
}

async function loadGlobalProducts(more) {
  const grid = document.getElementById('global-products-grid');
  if (!grid) return;
  const store = document.getElementById('global-store-filter').value;
  const sort = document.getElementById('global-sort').value;
  const minAds = document.getElementById('global-min-ads').value || 0;
  const country = (document.getElementById('global-country-filter') || {}).value || '';
  const keyword = (document.getElementById('global-keyword-filter') || {}).value || '';
  const state = (document.getElementById('global-state-filter') || {}).value || '';
  const dz = (document.getElementById('global-dz-filter') || {}).value || '';
  const filt = new URLSearchParams();
  if (dz) filt.set('dz', dz);
  if (store) filt.set('store', store);
  if (country) filt.set('country', country);
  if (keyword) filt.set('keyword', keyword);
  if (state) filt.set('state', state);
  const exportLink = document.getElementById('global-export');
  if (exportLink) exportLink.href = '/api/global/products.csv' + (filt.toString() ? '?' + filt.toString() : '');
  globalOffset = more ? globalOffset + GLOBAL_PAGE : 0;
  const moreBtn = document.getElementById('global-more');
  if (!more) grid.innerHTML = '<div class="col-span-full py-12 text-center text-slate-500 font-bold">… جاري التحميل</div>';
  if (moreBtn) moreBtn.disabled = true;
  const qs = new URLSearchParams({ sort, min_ads: minAds, limit: String(GLOBAL_PAGE), offset: String(globalOffset) });
  filt.forEach((v, k) => qs.set(k, v));
  const r = await fetch('/api/global/products?' + qs.toString());
  const d = await r.json();
  const products = d.products || [];
  products.forEach(p => { adCache[String(p.ad_id)] = p; });
  if (!more) {
    globalTotal = d.total || 0;
    renderGlobalStateStrip(d.state_counts);
  }
  const html = products.map(globalCardHtml).join('');
  if (more) grid.insertAdjacentHTML('beforeend', html);
  else grid.innerHTML = html || '<div class="col-span-full py-16 text-center text-slate-500 font-bold bg-white border border-[#cfe0f5] rounded-2xl">لا توجد منتجات بعد. افحص كلمة أو متجراً، أو غيّر الفلتر.</div>';
  const shown = Math.min(globalOffset + products.length, globalTotal);
  const counter = document.getElementById('global-products-count');
  if (counter) counter.innerText = `${shown} من ${globalTotal} منتج · ${d.total_ads || 0} إعلان`;
  if (moreBtn) {
    moreBtn.disabled = false;
    moreBtn.classList.toggle('hidden', shown >= globalTotal);
  }
}

async function addGlobalTarget() {
  const val = document.getElementById('global-target-value').value.trim();
  const label = document.getElementById('global-target-label').value.trim();
  if (!val) return alert('اكتب دومين المتجر أولاً.');
  const r = await fetch('/api/global/targets', {
    method: 'POST', headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ value: val, label }),
  });
  const d = await r.json().catch(() => ({}));
  if (!d.ok) return alert(d.error || 'تعذر إضافة المتجر.');
  document.getElementById('global-target-value').value = '';
  document.getElementById('global-target-label').value = '';
  await loadGlobal();
  alert('أُضيف المتجر. اضغط «فحص الآن» لسحب إعلاناته.');
}

async function addGlobalKeyword() {
  const val = document.getElementById('global-kw-value').value.trim();
  const country = document.getElementById('global-kw-country').value;
  const match = (document.getElementById('global-kw-match') || {}).value || 'exact';
  if (!val) return alert('اكتب كلمة البحث أولاً.');
  const r = await fetch('/api/global/targets', {
    method: 'POST', headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ kind: 'keyword', value: val, country, match }),
  });
  const d = await r.json().catch(() => ({}));
  if (!d.ok) return alert(d.error || 'تعذر إضافة الكلمة.');
  document.getElementById('global-kw-value').value = '';
  await scanGlobalTarget(d.target_id);
  await loadGlobal();
}

async function scanGlobalTarget(id, btn) {
  if (btn) btn.disabled = true;
  try {
    const r = await fetch('/api/global/targets/' + id + '/scan', { method: 'POST' });
    const d = await r.json().catch(() => ({}));
    alert(d.already_queued ? 'الفحص في قائمة الانتظار بالفعل.' : (d.ok ? 'أُضيف الفحص. ستظهر النتائج بعد انتهائه.' : 'تعذر بدء الفحص.'));
    setTimeout(loadGlobal, 15000);
    setTimeout(loadGlobal, 45000);
  } finally {
    if (btn) btn.disabled = false;
  }
}

async function scanAllGlobal() {
  const r = await fetch('/api/global/scan-all', { method: 'POST' });
  const d = await r.json().catch(() => ({}));
  alert(d.enqueued ? `أُضيف ${d.enqueued} فحص.` : 'لا توجد متاجر جاهزة للفحص الآن.');
  loadGlobalTargets();
}

async function delGlobalTarget(id) {
  if (!confirm('حذف هذا العنصر من السوق الخارجي؟ (الإعلانات المسحوبة تبقى)')) return;
  await fetch('/api/global/targets/' + id, { method: 'DELETE' });
  loadGlobal();
}
