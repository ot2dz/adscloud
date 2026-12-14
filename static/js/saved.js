// ── Phase 7: Saved & Alert Rules ──────────────────────────────────────
let _savedData = null;
let _savedActiveFolder = 'all'; // 'all' | 'products' | 'competitors' | 'cat:<id>'

function _savedRelTime(iso) {
  if (!iso) return '—';
  const d = new Date(iso);
  if (isNaN(d.getTime())) return String(iso).slice(0, 10);
  const diffMin = Math.max(0, Math.round((Date.now() - d.getTime()) / 60000));
  if (diffMin < 2) return 'الآن';
  if (diffMin < 60) return `قبل ${diffMin} دقيقة`;
  const h = Math.round(diffMin / 60);
  if (h < 24) return h === 1 ? 'قبل ساعة' : (h === 2 ? 'قبل ساعتين' : `قبل ${h} ساعات`);
  const days = Math.round(h / 24);
  if (days === 1) return 'أمس';
  if (days <= 7) return `منذ ${days} أيام`;
  return String(iso).slice(0, 10);
}

async function loadSaved() {
  const grid = document.getElementById('saved-items-grid');
  if (!grid) return;
  try {
    const r = await fetch('/api/saved/overview' + adminUserParam('?'), { credentials: 'same-origin' });
    if (!r.ok) throw new Error('HTTP ' + r.status);
    _savedData = await r.json();
    if (typeof catLoad === 'function') await catLoad();
    renderSavedFolders();
    renderSavedItems();
    renderSavedAlerts();
    renderSavedRules();
  } catch (_e) {
    grid.innerHTML = '<div class="col-span-full bg-white border border-line rounded-2xl py-10 text-center text-sm text-rose-600 font-semibold">تعذر تحميل المحفوظات.</div>';
  }
}

function selectSavedFolder(key) {
  _savedActiveFolder = String(key || 'all');
  renderSavedFolders();
  renderSavedItems();
}

function renderSavedFolders() {
  const bar = document.getElementById('saved-folders-bar');
  if (!bar || !_savedData) return;
  const prods = _savedData.products || [];
  const comps = _savedData.competitors || [];
  const folders = _savedData.folders || [];
  const totalAll = prods.length + comps.length;

  const countForCat = (cid) => {
    const nCid = Number(cid);
    const pCnt = prods.filter(p => (p.category_ids || []).includes(nCid)).length;
    const cCnt = comps.filter(c => (c.category_ids || []).includes(nCid)).length;
    return pCnt + cCnt;
  };

  const pills = [
    `<button type="button" class="saved-fold ${_savedActiveFolder === 'all' ? 'on' : ''}" data-key="all" onclick="selectSavedFolder(this.dataset.key)">⭐ كل المحفوظات <small class="num">${totalAll}</small></button>`,
    `<button type="button" class="saved-fold ${_savedActiveFolder === 'products' ? 'on' : ''}" data-key="products" onclick="selectSavedFolder(this.dataset.key)">📦 منتجات محفوظة <small class="num">${prods.length}</small></button>`,
    `<button type="button" class="saved-fold ${_savedActiveFolder === 'competitors' ? 'on' : ''}" data-key="competitors" onclick="selectSavedFolder(this.dataset.key)">🏪 منافسين نراقبهم <small class="num">${comps.length}</small></button>`,
  ];

  folders.forEach(f => {
    const key = 'cat:' + Number(f.id);
    const on = _savedActiveFolder === key ? 'on' : '';
    const cnt = countForCat(f.id);
    pills.push(
      `<span class="saved-fold ${on}">` +
        `<button type="button" class="flex items-center gap-1.5" data-key="${escT(key)}" onclick="selectSavedFolder(this.dataset.key)">` +
          `📁 ${escT(f.name)} <small class="num">${cnt}</small>` +
        `</button>` +
        `<button type="button" class="text-[11px] text-muted hover:text-rose-600 ms-1" data-cid="${Number(f.id)}" data-name="${escT(f.name)}" onclick="deleteSavedFolder(this)" title="حذف المجلد">✕</button>` +
      `</span>`
    );
  });

  bar.innerHTML = pills.join('');
}

function _savedProductCardHtml(w) {
  const ad = w.ad || null;
  if (ad && typeof adCache === 'object' && adCache) {
    adCache[String(ad.ad_id)] = ad;
  }
  const title = (ad && typeof productTitleFromAd === 'function')
    ? productTitleFromAd(ad)
    : (w.page_name || w.store_domain || 'منتج محفوظ');
  const img = (ad && ad.preview_image_url) || w.preview_image_url || '';
  const dom = (ad && ad.store_domain) || w.store_domain || '';
  const days = Number((ad && ad.days_active) || w.days_active || 1);
  const active = ad ? Boolean(ad.is_active) : Boolean(w.is_active);
  const stageCode = active ? (days >= 21 ? 'winner' : 'testing') : 'ended';
  const badgeHtml = (window.AdsUI && window.AdsUI.verdictBadge)
    ? window.AdsUI.verdictBadge(stageCode)
    : '';
  const adId = (ad && ad.ad_id) || w.ad_id || '';
  const catBtn = (typeof catButtonHtml === 'function') ? catButtonHtml('winning', w.id) : '';
  const catTags = (typeof catTagsHtml === 'function') ? catTagsHtml('winning', w.id) : '';

  return `<article class="bg-white border border-line rounded-2xl overflow-hidden flex flex-col transition hover:border-[#f3c9b3]">
    <div class="relative aspect-[16/10] bg-soft overflow-hidden cursor-pointer" data-ad-id="${escT(adId)}" onclick="openSavedProductEl(this)">
      ${img ? `<img src="${escT(img)}" alt="" class="w-full h-full object-cover" loading="lazy">` : '<div class="w-full h-full grid place-items-center text-3xl text-muted">📦</div>'}
      <div class="absolute top-2.5 right-2.5 flex items-center gap-1.5">${badgeHtml}</div>
      <div class="absolute top-2.5 left-2.5 text-[11px] font-bold px-2 py-0.5 rounded-full bg-black/65 text-white num">${days} يوم</div>
    </div>
    <div class="p-3.5 flex-1 flex flex-col gap-2">
      <div class="cursor-pointer" data-ad-id="${escT(adId)}" onclick="openSavedProductEl(this)">
        <h4 class="text-sm font-bold text-ink line-clamp-1">${escT(title)}</h4>
        <div class="text-xs text-muted mt-0.5 truncate" dir="ltr" style="text-align:right">${escT(dom || w.page_name || '—')}</div>
      </div>
      ${w.notes ? `<div class="text-xs text-ink bg-soft rounded-lg px-2.5 py-1.5 line-clamp-2">📝 ${escT(w.notes)}</div>` : ''}
      ${catTags ? `<div class="flex flex-wrap gap-1">${catTags}</div>` : ''}
      <div class="mt-auto pt-2 border-t border-line flex items-center justify-between gap-2">
        <div class="flex items-center gap-1.5">
          ${adId ? `<button type="button" data-ad-id="${escT(adId)}" onclick="openSavedProductEl(this)" class="text-xs font-bold text-brand-ink hover:underline">التفاصيل ←</button>` : ''}
          ${catBtn}
        </div>
        <button type="button" data-wid="${Number(w.id)}" onclick="removeSavedProduct(this.dataset.wid)" class="text-xs text-amber-500 hover:text-rose-600 font-bold" title="إزالة من المحفوظات">⭐ إزالة</button>
      </div>
    </div>
  </article>`;
}

function _savedCompetitorCardHtml(c) {
  const label = c.label || c.target_value || 'منافس';
  const val = c.target_value || '';
  const typeAr = { page: 'صفحة', domain: 'متجر', keyword: 'كلمة', custom_url: 'رابط' }[c.type] || c.type;
  const adsCount = Number(c.ads_count || 0);
  const isDom = c.type === 'domain';
  const catBtn = (typeof catButtonHtml === 'function') ? catButtonHtml('target', c.id) : '';
  const catTags = (typeof catTagsHtml === 'function') ? catTagsHtml('target', c.id) : '';

  return `<article class="bg-white border border-line rounded-2xl p-4 flex flex-col gap-2.5 transition hover:border-[#f3c9b3]">
    <div class="flex items-center justify-between gap-2">
      <div class="flex items-center gap-2.5 min-w-0">
        <div class="w-10 h-10 rounded-xl bg-brand-soft text-brand-ink grid place-items-center font-bold text-base shrink-0">🏪</div>
        <div class="min-w-0">
          <b class="text-sm text-ink block truncate">${escT(label)}</b>
          <small class="text-xs text-muted font-mono block truncate" dir="ltr" style="text-align:right">${escT(val)}</small>
        </div>
      </div>
      <span class="v b shrink-0">${escT(typeAr)}</span>
    </div>
    <div class="text-xs text-muted flex items-center gap-3">
      <span><b class="text-ink num">${adsCount}</b> إعلان محفوظ</span>
      <span>· كل <b class="num">${Number(c.interval_hours || 12)}</b> ساعة</span>
    </div>
    ${catTags ? `<div class="flex flex-wrap gap-1">${catTags}</div>` : ''}
    <div class="mt-auto pt-2 border-t border-line flex items-center justify-between gap-2">
      <div class="flex items-center gap-2">
        ${isDom ? `<button type="button" data-domain="${escT(val)}" onclick="openCompetitorStore(this.dataset.domain)" class="text-xs font-bold text-brand-ink hover:underline">افتح المتجر ←</button>` : `<button type="button" onclick="showTab('targets')" class="text-xs font-bold text-brand-ink hover:underline">افتح في المنافسون ←</button>`}
        ${catBtn}
      </div>
      <span class="text-[11px] text-emerald-700 font-semibold">${c.enabled ? '● مراقَب' : '⏸ متوقف'}</span>
    </div>
  </article>`;
}

function renderSavedItems() {
  const grid = document.getElementById('saved-items-grid');
  if (!grid || !_savedData) return;
  let prods = _savedData.products || [];
  let comps = _savedData.competitors || [];

  if (_savedActiveFolder === 'products') {
    comps = [];
  } else if (_savedActiveFolder === 'competitors') {
    prods = [];
  } else if (_savedActiveFolder.startsWith('cat:')) {
    const cid = Number(_savedActiveFolder.slice(4));
    prods = prods.filter(p => (p.category_ids || []).includes(cid));
    comps = comps.filter(c => (c.category_ids || []).includes(cid));
  }

  const cards = prods.map(_savedProductCardHtml).concat(comps.map(_savedCompetitorCardHtml));
  if (!cards.length) {
    grid.innerHTML = `<div class="col-span-full bg-white border border-line rounded-2xl py-12 px-6 text-center space-y-2">
      <div class="text-3xl">⭐</div>
      <div class="text-sm font-bold text-ink">هذا المجلد فارغ حالياً</div>
      <p class="text-xs text-muted max-w-md mx-auto">اضغط على النجمة ☆ في أي منتج داخل بنك الإعلانات، أو زر «🔔 راقب هذا المتجر» في المنافسون، ليظهر هنا تلقائياً.</p>
      <div class="pt-2 flex justify-center gap-2">
        <button type="button" onclick="showTab('ads')" class="px-3.5 py-2 rounded-xl bg-brand text-white text-xs font-bold">🗂 افتح بنك الإعلانات</button>
        <button type="button" onclick="showTab('targets')" class="px-3.5 py-2 rounded-xl border border-line bg-white text-ink text-xs font-semibold">🏪 افتح المنافسون</button>
      </div>
    </div>`;
    return;
  }
  grid.innerHTML = cards.join('');
}

function renderSavedAlerts() {
  const box = document.getElementById('saved-alerts-list');
  const badge = document.getElementById('saved-alerts-badge');
  if (!box || !_savedData) return;
  const alerts = _savedData.alerts || [];
  if (badge) badge.textContent = alerts.length ? `${alerts.length} حديثة` : 'لا جديد';
  if (!alerts.length) {
    box.innerHTML = '<div class="py-5 text-center text-xs text-muted leading-relaxed">لا توجد تنبيهات بعد. عند تغيّر حالة منتج محفوظ أو إطلاق إعلان جديد لمتجر مراقَب، سيظهر هنا فوراً.</div>';
    return;
  }
  const iconFor = (k) => {
    if (k === 'stopped') return { ic: '⛔', bg: 'var(--red-soft)' };
    if (k === 'resumed' || k === 'comeback') return { ic: '🔁', bg: 'var(--blue-soft)' };
    if (k === 'winning' || k === 'scaling') return { ic: '📈', bg: 'var(--green-soft)' };
    return { ic: '🏪', bg: 'var(--brand-soft)' };
  };
  box.innerHTML = alerts.map(a => {
    const sty = iconFor(a.kind);
    return `<div class="saved-al">
      <div class="ic" style="background:${sty.bg}">${sty.ic}</div>
      <div class="min-w-0 flex-1">
        <div class="text-ink leading-snug break-words">${escT(a.title)}</div>
        <small>${escT(_savedRelTime(a.at))}${a.source === 'telegram' ? ' · تيليغرام' : ''}</small>
      </div>
    </div>`;
  }).join('');
}

function renderSavedRules() {
  if (!_savedData) return;
  const r = _savedData.rules || {};
  const setToggle = (id, on) => {
    const el = document.getElementById(id);
    if (!el) return;
    el.classList.toggle('on', !!on);
    el.setAttribute('aria-checked', on ? 'true' : 'false');
  };
  setToggle('rule-toggle-scaling', r.rule_saved_scaling);
  setToggle('rule-toggle-store', r.rule_store_new_product);
  setToggle('rule-toggle-niche', r.rule_niche_winner);
  setToggle('rule-toggle-telegram', r.send_telegram);

  const sel = document.getElementById('rule-niche-select');
  if (sel) {
    const niches = _savedData.niches || [];
    sel.innerHTML = ['<option value="">كل الفئات</option>'].concat(
      niches.map(n => `<option value="${escT(n.slug)}">${escT(n.name)}</option>`)
    ).join('');
    sel.value = r.niche_slug || '';
  }

  const hint = document.getElementById('saved-tg-hint');
  if (hint) {
    if (r.telegram_configured) {
      hint.innerHTML = '✅ بوت تيليغرام مربوط وجاهز للإرسال عبر <span class="font-mono">notify.py</span>.';
    } else if (isAdmin()) {
      hint.innerHTML = '⚠️ تيليغرام غير مضبوط بعد — <button type="button" onclick="showTab(\'settings\')" class="text-brand-ink font-bold hover:underline">اضبطه من الإعدادات</button>.';
    } else {
      hint.textContent = '⚠️ إرسال تيليغرام يحتاج تفعيل البوت من طرف المدير.';
    }
  }
}

async function _persistAlertRules(patch) {
  const st = document.getElementById('saved-rules-status');
  try {
    const r = await fetch('/api/alerts/rules', {
      method: 'PATCH',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(patch),
    });
    const d = await r.json();
    if (d && d.rules && _savedData) {
      _savedData.rules = d.rules;
      renderSavedRules();
    }
    if (st) {
      st.classList.remove('hidden');
      clearTimeout(window._savedRuleTimer);
      window._savedRuleTimer = setTimeout(() => st.classList.add('hidden'), 1800);
    }
  } catch (_e) {}
}

function toggleAlertRule(key) {
  if (!_savedData || !_savedData.rules) return;
  const nextVal = !_savedData.rules[key];
  _savedData.rules[key] = nextVal;
  renderSavedRules();
  const patch = {};
  patch[key] = nextVal;
  _persistAlertRules(patch);
}

function saveAlertRuleNiche(slug) {
  if (!_savedData || !_savedData.rules) return;
  _savedData.rules.niche_slug = slug || '';
  _persistAlertRules({ niche_slug: slug || '' });
}

async function createSavedFolder() {
  const name = prompt('اسم المجلد الجديد (مثلاً: منتجات للتجربة، أفكار رمضان):');
  if (!name || !name.trim()) return;
  const r = await fetch('/api/categories', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ name: name.trim() }),
  });
  const d = await r.json().catch(() => ({}));
  if (!r.ok || !d.ok) {
    alert(d.error || 'تعذر إنشاء المجلد');
    return;
  }
  await loadSaved();
}

async function deleteSavedFolder(btn) {
  const cid = Number(btn.dataset.cid);
  const name = btn.dataset.name || 'هذا المجلد';
  if (!confirm(`حذف المجلد «${name}»؟ (العناصر المحفوظة بداخله لن تُحذف)`)) return;
  const r = await fetch('/api/categories/' + cid, { method: 'DELETE' });
  if (r.ok) {
    if (_savedActiveFolder === 'cat:' + cid) _savedActiveFolder = 'all';
    await loadSaved();
  }
}

function openSavedProductEl(el) {
  const aid = el.dataset.adId;
  if (!aid) return;
  if (typeof openAdDetails === 'function' && adCache && adCache[String(aid)]) {
    openAdDetails(aid);
  }
}

async function removeSavedProduct(wid) {
  if (!confirm('إزالة هذا المنتج من المحفوظات؟')) return;
  const r = await fetch('/api/winning/' + Number(wid), { method: 'DELETE' });
  if (r.ok) {
    await loadSaved();
    if (typeof loadWinningKeys === 'function') loadWinningKeys();
  }
}
