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

async function loadGlobalProducts() {
  const el = document.getElementById('global-products-list');
  if (!el) return;
  const store = document.getElementById('global-store-filter').value;
  const sort = document.getElementById('global-sort').value;
  const minAds = document.getElementById('global-min-ads').value || 0;
  const country = (document.getElementById('global-country-filter') || {}).value || '';
  const keyword = (document.getElementById('global-keyword-filter') || {}).value || '';
  const state = (document.getElementById('global-state-filter') || {}).value || '';
  const filt = new URLSearchParams();
  if (store) filt.set('store', store);
  if (country) filt.set('country', country);
  if (keyword) filt.set('keyword', keyword);
  if (state) filt.set('state', state);
  const exportLink = document.getElementById('global-export');
  if (exportLink) exportLink.href = '/api/global/products.csv' + (filt.toString() ? '?' + filt.toString() : '');
  el.innerHTML = '<tr><td colspan="10" class="py-8 text-center text-slate-500 font-bold">… جاري التحميل</td></tr>';
  const qs = new URLSearchParams({ sort, min_ads: minAds, limit: '100' });
  filt.forEach((v, k) => qs.set(k, v));
  const r = await fetch('/api/global/products?' + qs.toString());
  const d = await r.json();
  const products = d.products || [];
  const counter = document.getElementById('global-products-count');
  if (counter) counter.innerText = `${products.length} من ${d.total || 0} منتج · ${d.total_ads || 0} إعلان`;
  if (!products.length) {
    el.innerHTML = '<tr><td colspan="10" class="py-8 text-center text-slate-500 font-bold">لا توجد منتجات بعد. افحص كلمة أو متجراً، أو غيّر الفلتر.</td></tr>';
    return;
  }
  el.innerHTML = products.map(p => {
    const g = p.group || {};
    const h = p.hunter || null;
    const img = p.preview_image_url
      ? `<img src="${escT(p.preview_image_url)}" alt="" loading="lazy" class="w-12 h-12 rounded-lg object-cover bg-slate-100 shrink-0" onerror="this.remove()">`
      : '<div class="w-12 h-12 rounded-lg bg-slate-100 shrink-0"></div>';
    const body = escT(String(p.body || '').slice(0, 120));
    return `
      <tr class="hover:bg-[#f8fbff]">
        <td class="py-3 px-5">
          <div class="flex items-center gap-2.5 max-w-md">
            ${img}
            <div class="min-w-0">
              <div class="text-[12.5px] font-bold text-[#102a56] line-clamp-2">${body || '—'}</div>
              <div class="text-[11px] text-slate-500 truncate">${escT(p.page_name || '')}</div>
            </div>
          </div>
        </td>
        <td class="px-3 text-[11px] font-mono text-slate-600">${escT(p.store_domain || '')}</td>
        <td class="px-3 text-[11px] font-bold whitespace-nowrap">${stateChipHtml(p) || '<span class="text-slate-400">—</span>'}</td>
        <td class="px-3 text-center font-bold num">${g.count || 0}</td>
        <td class="px-3 text-center num text-emerald-700">${g.active || 0}</td>
        <td class="px-3 text-center num">${g.max_days || 0}</td>
        <td class="px-3 text-right text-[11px] font-mono">${escT(String(g.last_launch || '').slice(0, 10))}</td>
        <td class="px-3 text-center num">${g.texts || 0}</td>
        <td class="px-3 text-center">
          <span class="text-[11px] font-bold px-2 py-0.5 rounded-full ${h && h.score >= 70 ? 'bg-emerald-100 text-emerald-800' : (h && h.score >= 40 ? 'bg-amber-100 text-amber-800' : 'bg-slate-100 text-slate-600')}">
            ${h ? h.score : (p.hunter_score || 0)}
          </span>
        </td>
        <td class="px-5 text-center whitespace-nowrap">
          <button data-key="${escT(g.key || '')}" data-title="${escT((p.page_name || '') + ' — ' + (g.count || 0) + ' إعلان')}" onclick="openGroupModal(this.dataset.key, this.dataset.title, 'global')"
            class="text-xs px-2.5 py-1 rounded-lg bg-[#174ea6] hover:bg-[#123f87] text-white font-bold transition">عرض الإعلانات</button>
          ${safeUrl(p.link_url) ? `<a href="${safeUrl(p.link_url)}" target="_blank" rel="noopener" class="text-xs text-blue-700 font-bold px-2">المنتج</a>` : ''}
        </td>
      </tr>`;
  }).join('');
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
