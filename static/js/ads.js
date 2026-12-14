// ── Ads pagination ──
let adsPage = 1;
let adsTotal = 0;
let adsPageSize = 60;
try { adsPageSize = parseInt(localStorage.getItem('adsPageSize')) || 60; } catch (_e) {}
let adsFilterKey = '';
let groupMode = true;
try { groupMode = localStorage.getItem('adsGroupMode') !== '0'; } catch (_e) {}

function setGroupMode(on) {
  groupMode = !!on;
  try { localStorage.setItem('adsGroupMode', groupMode ? '1' : '0'); } catch (_e) {}
  syncViewModeButtons();
  loadAds();
}

function syncViewModeButtons() {
  const cBtn = document.getElementById('view-mode-cards');
  const rBtn = document.getElementById('view-mode-raw');
  const chk = document.getElementById('group-toggle');
  if (cBtn) cBtn.classList.toggle('on', groupMode);
  if (rBtn) rBtn.classList.toggle('on', !groupMode);
  if (chk) chk.checked = groupMode;
  const grid = document.getElementById('ads');
  if (grid) {
    grid.className = groupMode
      ? 'grid sm:grid-cols-2 lg:grid-cols-3 xl:grid-cols-4 gap-4'
      : 'grid sm:grid-cols-2 xl:grid-cols-3 gap-4';
  }
}

function adsPageCount() { return Math.max(1, Math.ceil(adsTotal / adsPageSize)); }

function goToAdsPage(n) {
  adsPage = Math.min(Math.max(1, n), adsPageCount());
  loadAds({ keepPage: true, scroll: true, usePrefetch: true });
}

// ── Request bookkeeping ──
// Only the newest loadAds() may draw: a slow answer for old filters is
// aborted instead of overwriting the results of the filters chosen since.
let adsAbort = null;
// Pages fetched ahead of time (the next page, the one before), so paging is
// instant. Short-lived and only used for page clicks: refreshes after a
// scrape or a filter change always ask the server.
const adsPrefetch = new Map();   // url -> { at, promise }
const ADS_PREFETCH_TTL = 60000;

function adsPageUrl(page) {
  return `${adsFilterKey}&limit=${adsPageSize}&offset=${(page - 1) * adsPageSize}`;
}

function prefetchAdsPage(page) {
  if (page < 1 || page > adsPageCount() || !adsFilterKey) return;
  const url = adsPageUrl(page);
  const hit = adsPrefetch.get(url);
  if (hit && Date.now() - hit.at < ADS_PREFETCH_TTL) return;
  const promise = fetch(url).then(r => (r.ok ? r.json() : null)).catch(() => null);
  adsPrefetch.set(url, { at: Date.now(), promise });
  if (adsPrefetch.size > 8) adsPrefetch.delete(adsPrefetch.keys().next().value);
}

function takePrefetched(url) {
  const hit = adsPrefetch.get(url);
  adsPrefetch.delete(url);
  return hit && Date.now() - hit.at < ADS_PREFETCH_TTL ? hit.promise : null;
}

function prefetchNeighbours() {
  // Wait until the browser is idle so the visible page's images go first.
  const run = () => { prefetchAdsPage(adsPage + 1); prefetchAdsPage(adsPage - 1); };
  if (window.requestIdleCallback) requestIdleCallback(run, { timeout: 2000 });
  else setTimeout(run, 600);
}

function setAdsLoading(on) {
  const grid = document.getElementById('ads');
  if (!grid) return;
  if (on && !grid.children.length) {
    // First load: placeholder cards instead of an empty page.
    grid.innerHTML = Array.from({ length: 8 }, () => `
      <div class="ads-skeleton bg-white border border-[#d7e3f4] rounded-2xl overflow-hidden">
        <div class="aspect-[4/3] bg-[#eef3f9]"></div>
        <div class="p-3.5 space-y-2"><div class="h-4 w-2/3 rounded bg-[#eef3f9]"></div>
        <div class="h-3 w-1/2 rounded bg-[#eef3f9]"></div><div class="h-3 w-full rounded bg-[#eef3f9]"></div></div>
      </div>`).join('');
  }
  grid.classList.toggle('ads-loading', !!on);
}

function setAdsPageSize(v) {
  adsPageSize = parseInt(v) || 60;
  try { localStorage.setItem('adsPageSize', adsPageSize); } catch (_e) {}
  adsPage = 1;
  loadAds({ keepPage: true });
}

function renderAdsPager() {
  const pages = adsPageCount();
  const from = adsTotal ? (adsPage - 1) * adsPageSize + 1 : 0;
  const to = Math.min(adsPage * adsPageSize, adsTotal);
  // Compact page list: 1 … p-2 p-1 [p] p+1 p+2 … last
  const nums = [];
  for (let i = 1; i <= pages; i++) {
    if (i === 1 || i === pages || Math.abs(i - adsPage) <= 2) nums.push(i);
    else if (nums[nums.length - 1] !== '…') nums.push('…');
  }
  const btn = (label, page, opts = {}) => `<button ${opts.disabled ? 'disabled' : `onclick="goToAdsPage(${page})"`}
      class="min-w-[2rem] px-2.5 py-1.5 rounded-lg border font-bold transition ${opts.active
        ? 'bg-blue-600 text-white border-blue-600'
        : opts.disabled ? 'bg-slate-50 text-slate-300 border-slate-200 cursor-not-allowed'
        : 'bg-white text-slate-700 border-[#cfe0f5] hover:bg-[#eef6ff]'}">${label}</button>`;
  const html = `
    <span>عرض <b class="num text-slate-800">${from}–${to}</b> من <b class="num text-blue-700">${adsTotal}</b></span>
    <div class="flex flex-wrap items-center gap-1" dir="rtl">
      ${btn('→ السابق', adsPage - 1, { disabled: adsPage <= 1 })}
      ${nums.map(n => n === '…' ? '<span class="px-1 text-slate-400">…</span>' : btn(n, n, { active: n === adsPage })).join('')}
      ${btn('التالي ←', adsPage + 1, { disabled: adsPage >= pages })}
    </div>
    <label class="flex items-center gap-1.5">لكل صفحة:
      <select onchange="setAdsPageSize(this.value)" class="bg-white border border-[#cfe0f5] rounded-lg px-2 py-1 font-bold text-slate-700">
        ${[30, 60, 120, 240].map(n => `<option value="${n}" ${n === adsPageSize ? 'selected' : ''}>${n}</option>`).join('')}
      </select>
    </label>`;
  document.querySelectorAll('.ads-pager').forEach(el => {
    el.innerHTML = adsTotal > 0 ? html : '';
  });
}

// ── Live scrape: quietly refresh the CURRENT filtered page ──
// New ads stream over SSE while a scrape runs. Instead of injecting them into
// the grid (which mixed unfiltered results into a filtered view), we ask the
// server for the current filters/sort/page every few seconds and merge only
// what is genuinely new.
let liveRefreshTimer = null;
let liveEpoch = 0;
let liveDirty = false;

function cancelLiveRefresh() {
  liveEpoch++;                 // any in-flight live answer is now stale
  liveDirty = false;
  if (liveRefreshTimer) {
    clearTimeout(liveRefreshTimer);
    liveRefreshTimer = null;
  }
}

function scheduleLiveRefresh() {
  liveDirty = true;
  if (liveRefreshTimer) return; // one refresh every ~4s, not one per ad
  liveRefreshTimer = setTimeout(liveRefreshNow, 4000);
}

function prependLiveCards(fresh) {
  const grid = document.getElementById('ads');
  if (!grid || !fresh.length) return;
  // Insert new cards above, but compensate the scroll so the viewport does
  // not jump. Nothing is rebuilt, so an open modal or a playing video lives on.
  const before = grid.scrollHeight;
  grid.insertAdjacentHTML('afterbegin', fresh.map(a => adCardHtml(a)).join(''));
  fresh.forEach(a => { adCache[String(a.ad_id)] = a; });
  ads = [...fresh, ...ads].slice(0, adsPageSize);
  while (grid.children.length > adsPageSize) grid.lastElementChild.remove();
  const after = grid.scrollHeight;
  if (after > before) window.scrollBy(0, after - before);
}

async function liveRefreshNow() {
  liveRefreshTimer = null;
  if (!liveDirty || !adsFilterKey) return;
  liveDirty = false;
  const epoch = liveEpoch;
  const newestView = !groupMode && adsPage === 1 &&
    document.getElementById('sort-by').value === 'collected_at';
  const offset = newestView ? 0 : (adsPage - 1) * adsPageSize;
  let d;
  try {
    const r = await fetch(`${adsFilterKey}&limit=${adsPageSize}&offset=${offset}`);
    d = await r.json();
  } catch (_e) {
    return;
  }
  if (epoch !== liveEpoch) return; // filters/page changed: loadAds owns the view now
  // The total comes from the server for the CURRENT filter (never +1 per ad).
  adsTotal = d.total || 0;
  document.getElementById('ads-total').innerText = adsTotal;
  if (groupMode && d.total_ads != null) {
    document.getElementById('ads-total-sub').innerText = `(من ${d.total_ads} إعلان)`;
  }
  renderAdsPager();
  // Only on the newest-first page 1: prepend ads that are not displayed yet.
  // Any other page/sort stays exactly as the user left it.
  if (newestView) {
    const existing = new Set(ads.map(a => String(a.ad_id)));
    const fresh = (d.ads || []).filter(a => !existing.has(String(a.ad_id)));
    if (fresh.length) prependLiveCards(fresh);
  }
  if (liveDirty) scheduleLiveRefresh();
}

async function loadAds(opts = {}) {
  cancelLiveRefresh();
  const q = document.getElementById('search').value;
  const dmin = document.getElementById('start-date-min').value;
  const dmax = document.getElementById('start-date-max').value;
  const mdays = document.getElementById('min-days').value || 0;
  const sort = document.getElementById('sort-by').value;
  updateFiltersCount();

  let url = `/api/ads?search=${encodeURIComponent(q)}&preset=${currentPreset}&start_date_min=${encodeURIComponent(dmin)}&start_date_max=${encodeURIComponent(dmax)}&min_days_active=${mdays}&sort_by=${sort}`;
  const smart = (typeof smartParams === 'function') ? smartParams() : null;
  url += smart !== null ? smart : priceFilterParams();
  const fv = (document.getElementById('found-via') || {}).value || '';
  if (fv) url += `&found_via=${encodeURIComponent(fv)}`;
  const pf = (document.getElementById('platform-filter') || {}).value || '';
  if (pf) url += `&platform=${encodeURIComponent(pf)}`;
  const sf = (document.getElementById('state-filter') || {}).value || '';
  if (sf && smart === null) url += `&state=${encodeURIComponent(sf)}`;
  if (pixelNetworkOnly) url += '&pixel_network=1';
  if (minProductAds > 1) url += `&min_product_ads=${minProductAds}`;
  if (currentKeywords.length) url += `&keywords=${encodeURIComponent(currentKeywords.join(','))}`;
  if (currentNiches.length && smart === null) url += `&niche=${encodeURIComponent(currentNiches.join(','))}`;

  if (currentTargetFilter) {
    if (currentTargetFilter.id) url += `&target_id=${currentTargetFilter.id}`;
    if (currentTargetFilter.type === 'job') {
      url += `&found_job_id=${encodeURIComponent(currentTargetFilter.value)}`;
    } else if (currentTargetFilter.type === 'page') {
      url += `&page_id=${encodeURIComponent(currentTargetFilter.value)}`;
    } else if (currentTargetFilter.type === 'advertiser') {
      url += `&page_id=${encodeURIComponent(currentTargetFilter.value)}&store_domain=${encodeURIComponent(currentTargetFilter.domain)}`;
    } else if (currentTargetFilter.type === 'domain' || currentTargetFilter.type === 'network') {
      url += `&store_domain=${encodeURIComponent(currentTargetFilter.value)}`;
    } else if (currentTargetFilter.type === 'keyword') {
      url += `&query=${encodeURIComponent(currentTargetFilter.value)}`;
    }
  }

  url += adminUserParam('&');
  if (groupMode) url += '&group=1';

  // A change of filters/sort goes back to page 1; plain refreshes (after a
  // scrape, periodic reloads) keep the page the user is reading.
  if (url !== adsFilterKey) {
    adsFilterKey = url;
    adsPrefetch.clear();
    if (!opts.keepPage) adsPage = 1;
  }

  if (adsAbort) adsAbort.abort();
  const ctrl = adsAbort = new AbortController();
  const pageUrl = adsPageUrl(adsPage);
  const ready = opts.usePrefetch ? takePrefetched(pageUrl) : null;
  if (!opts.usePrefetch) adsPrefetch.clear();   // a refresh: older prefetches may be stale
  setAdsLoading(true);
  let d;
  try {
    d = ready ? await ready : null;
    if (!d) {
      const r = await fetch(pageUrl, { signal: ctrl.signal });
      d = await r.json();
    }
  } catch (e) {
    if (e && e.name === 'AbortError') return;   // a newer loadAds() owns the view
    setAdsLoading(false);
    throw e;
  }
  if (ctrl !== adsAbort) return;                // superseded while waiting
  adsAbort = null;
  setAdsLoading(false);
  adsTotal = d.total || 0;
  // Page beyond the end (e.g. ads were deleted): jump to the last page.
  if (adsPage > adsPageCount() && adsTotal > 0) {
    adsPage = adsPageCount();
    return loadAds({ keepPage: true, scroll: opts.scroll });
  }
  ads = d.ads;
  syncViewModeButtons();
  renderAds();
  renderAdsPager();
  document.getElementById('ads-total-label').innerText = groupMode ? 'المنتجات:' : 'الإعلانات:';
  document.getElementById('ads-total-sub').innerText = groupMode && d.total_ads != null ? `(من ${d.total_ads} إعلان)` : '';
  document.getElementById('ads-total').innerText = adsTotal;
  if (opts.scroll) document.getElementById('ads-total').scrollIntoView({ behavior: 'smooth', block: 'start' });
  prefetchNeighbours();
}

function copyAdText(txt) {
  if (!txt) return alert('لا يوجد نص لنسخه');
  navigator.clipboard.writeText(txt).then(() => alert('تم نسخ نص الإعلان بنجاح'));
}

function renderAds() {
  const el = document.getElementById('ads');
  if (!ads.length) {
    el.innerHTML = '<div class="col-span-full py-16 text-center text-muted font-bold bg-white border border-line rounded-2xl">لا توجد منتجات أو إعلانات مطابقة للفلاتر المحددة.</div>';
    return;
  }
  ads.forEach(a => { adCache[String(a.ad_id)] = a; });
  el.innerHTML = ads.map(a => (groupMode ? productCardHtml(a) : adCardHtml(a))).join('');
  if (typeof window.drawSparks === 'function') window.drawSparks(el);
}

// Total active ads of the advertiser's page / store domain on Meta (not only
// the ads our searches collected). Filled in by the background counter.
function sizeTone(n) {
  if (n >= 50) return 'bg-rose-50 text-rose-700 border-rose-300';
  if (n >= 20) return 'bg-orange-50 text-orange-700 border-orange-300';
  return 'bg-[#eef6ff] text-[#174ea6] border-[#cfe0f5]';
}
function domainAdsUrl(dom) {
  return `https://www.facebook.com/ads/library/?active_status=active&ad_type=all&country=DZ&is_targeted_country=false&media_type=all&q=${encodeURIComponent('"' + dom + '"')}&search_type=keyword_exact_phrase&sort_data[direction]=desc&sort_data[mode]=total_impressions`;
}
// One page, all its active ads (a normal targeted scrape by page ID).
async function pullPageAds(pageId, btn) {
  if (!/^\d{5,25}$/.test(pageId)) return;
  btn.disabled = true;
  try {
    const r = await fetch('/api/start', {method: 'POST', headers: {'Content-Type': 'application/json'},
                                         body: JSON.stringify({mode: 'targeted', query: pageId, date_preset: 'all'})});
    const d = await r.json();
    if (!d.ok) { alert('⚠️ ' + (d.error || 'تعذّر بدء السحب')); btn.disabled = false; return; }
    btn.textContent = d.queued ? '🕒 في الانتظار' : '⏳ يُسحب الآن';
    if (typeof loadJobs === 'function') loadJobs();
  } catch (err) {
    alert('⚠️ ' + err.message);
    btn.disabled = false;
  }
}

function entityBadges(a) {
  const parts = [];
  if (a.page_id) {
    parts.push(a.page_total_ads != null
      ? `<a href="${pageAdsUrl(a.page_id)}" target="_blank" rel="noopener" title="كل إعلانات هذه الصفحة على فيسبوك" class="px-2 py-0.5 rounded-lg border font-bold ${sizeTone(a.page_total_ads)}">📄 <span class="num">${a.page_total_ads}</span> إعلان نشط للصفحة</a>`
      : `<span class="px-2 py-0.5 rounded-lg border border-slate-200 bg-slate-50 text-slate-400 font-semibold" title="سيُحسب تلقائياً عند توقف السحب">📄 ⏳ عدّ إعلانات الصفحة…</span>`);
    if (typeof isAdmin === 'function' && isAdmin()) {
      parts.push(`<button type="button" data-page="${escT(String(a.page_id))}" onclick="event.stopPropagation(); pullPageAds(this.dataset.page, this)" title="اسحب كل إعلانات هذه الصفحة النشطة إلى البنك" class="px-2 py-0.5 rounded-lg border border-emerald-300 bg-emerald-50 text-emerald-700 font-bold hover:bg-emerald-100">📥 اسحب كل إعلاناتها</button>`);
    }
  }
  if (a.store_domain) {
    const pagesNote = a.domain_pages > 1 ? ` · عبر ${a.domain_pages} صفحات` : '';
    parts.push(a.domain_total_ads != null
      ? `<a href="${domainAdsUrl(a.store_domain)}" target="_blank" rel="noopener" title="كل إعلانات هذا المتجر في الجزائر (كل الصفحات)" class="px-2 py-0.5 rounded-lg border font-bold ${sizeTone(a.domain_total_ads)}">🌐 <span class="num">${a.domain_total_ads}</span> إعلان للمتجر${pagesNote}</a>`
      : (pagesNote ? `<span class="px-2 py-0.5 rounded-lg border border-slate-200 bg-slate-50 text-slate-500 font-semibold">🌐 ⏳${pagesNote}</span>` : ''));
  }
  return parts.length ? `<div class="flex flex-wrap gap-1.5 mb-2.5 text-[11px]">${parts.join('')}</div>` : '';
}

// Colour band by how many ads one advertiser runs for the same product.
function groupTone(n) {
  if (n >= 10) return { ring: 'border-rose-400 ring-2 ring-rose-200', badge: 'bg-rose-600', label: 'توسّع قوي' };
  if (n >= 5) return { ring: 'border-orange-400 ring-2 ring-orange-100', badge: 'bg-orange-500', label: 'يتوسّع' };
  if (n >= 2) return { ring: 'border-blue-400 ring-1 ring-blue-100', badge: 'bg-blue-600', label: '' };
  return null;
}

async function openGroupModal(key, title, market) {
  const modal = document.getElementById('group-modal');
  const box = document.getElementById('group-modal-ads');
  document.getElementById('group-modal-title').innerText = title;
  box.innerHTML = '<div class="col-span-full py-10 text-center text-slate-500 font-bold">… جاري التحميل</div>';
  modal.classList.remove('hidden');
  document.body.style.overflow = 'hidden';
  const url = '/api/ads/group?key=' + encodeURIComponent(key)
    + (market === 'global' ? '&market=global' : '') + adminUserParam('&');
  const r = await fetch(url);
  const d = await r.json();
  (d.ads || []).forEach(a => { adCache[String(a.ad_id)] = a; });
  box.innerHTML = (d.ads || []).map(a => adCardHtml(a, { plain: true })).join('') ||
    '<div class="col-span-full py-10 text-center text-slate-500 font-bold">لا توجد إعلانات.</div>';
}

function closeGroupModal() {
  document.getElementById('group-modal').classList.add('hidden');
  document.body.style.overflow = '';
}

function closeAdModal() {
  const m = document.getElementById('ad-modal');
  if (m) m.classList.add('hidden');
  const b = document.getElementById('ad-modal-body');
  if (b) b.innerHTML = '';
  document.body.style.overflow = '';
}

// Build the Google phrase from ONE line/sentence only (never joins two lines).
// Emojis, symbols, punctuation and line breaks act as separators; prices,
// percentages, phone numbers, URLs and hashtags are dropped.
function adSearchSegments(body) {
  const normalized = String(body || '')
    .replace(/https?:\/\/\S+/g, ' ')
    .replace(/#[^\s#]+/g, ' ')
    .replace(/[\p{Extended_Pictographic}\uFE0F\u200D\u2600-\u27BF\u2B00-\u2BFF]/gu, '\n')
    .replace(/[،,.!?؟:;؛…\-–—|•·/\\()[\]{}"'’‘“”]+/g, '\n')
    .replace(/\r/g, '\n');
  return normalized.split('\n')
    .map(s => s
      .replace(/\+?[0-9٠-٩][0-9٠-٩\s\-]{6,}/g, ' ')
      .replace(/[0-9٠-٩]+\s*(دج|د\.ج|دينار|DA|DZD|درهم|ريال|ألف|الف)/gi, ' ')
      .replace(/[0-9٠-٩]+\s*%/g, ' ')
      .replace(/\s+/g, ' ')
      .trim())
    .filter(s => {
      const w = s.split(' ').filter(Boolean);
      return w.length >= 3 && /\p{L}/u.test(s);
    });
}

function adGoogleQuery(a) {
  const segments = adSearchSegments(a && a.body);
  if (!segments.length) return '';
  // Longest single segment (most distinctive), capped at 12 words.
  segments.sort((x, y) => y.split(' ').length - x.split(' ').length);
  const phrase = segments[0].split(' ').slice(0, 12).join(' ').slice(0, 140).trim();
  const page = String((a && a.page_name) || '').replace(/"/g, ' ').replace(/\s+/g, ' ').trim();
  let q = `site:facebook.com "${phrase}"`;
  if (page) q += ` "${page}"`;
  return q;
}

function searchAdOnGoogle(adId) {
  const a = adCache[String(adId)];
  const q = a && adGoogleQuery(a);
  if (!q) return alert('لا يوجد نص كافٍ في الإعلان للبحث عنه.');
  window.open('https://www.google.com/search?q=' + encodeURIComponent(q), '_blank', 'noopener');
}
function searchAdOnBing(adId) {
  const a = adCache[String(adId)];
  const q = a && adGoogleQuery(a);
  if (!q) return alert('لا يوجد نص كافٍ في الإعلان للبحث عنه.');
  window.open('https://www.bing.com/search?q=' + encodeURIComponent(q), '_blank', 'noopener');
}
function copyAdGoogleQuery(adId) {
  const a = adCache[String(adId)];
  const q = a && adGoogleQuery(a);
  if (!q) return alert('لا يوجد نص كافٍ في الإعلان للبحث عنه.');
  navigator.clipboard.writeText(q).then(() => alert('تم نسخ استعلام البحث:\n' + q)).catch(() => alert(q));
}

let _adModalReqId = 0;

function switchAdModalTab(tabName) {
  const modal = document.getElementById('ad-modal');
  if (!modal) return;
  modal.querySelectorAll('.pmodal-tabs button[data-pm-tab]').forEach(btn => {
    btn.classList.toggle('on', btn.dataset.pmTab === tabName);
  });
  modal.querySelectorAll('.pmodal-pane[data-pm-pane]').forEach(pane => {
    pane.classList.toggle('on', pane.dataset.pmPane === tabName);
  });
  if (tabName === 'nums' && window.AdsUI && typeof window.AdsUI.drawSparks === 'function') {
    window.AdsUI.drawSparks(modal);
  }
}

function recalcModalProfit() {
  const sellEl = document.getElementById('pm-sell');
  const buyEl = document.getElementById('pm-buy');
  const adEl = document.getElementById('pm-ad');
  const outEl = document.getElementById('pm-profit');
  const wrapEl = document.getElementById('pm-profit-wrap');
  if (!sellEl || !buyEl || !adEl || !outEl) return;
  const sell = Number(sellEl.value || 0);
  const buy = Number(buyEl.value || 0);
  const adCost = Number(adEl.value || 0);
  if (!sell || sell <= 0) {
    outEl.textContent = 'غير معروف';
    if (wrapEl) wrapEl.classList.remove('neg');
    return;
  }
  const delivery = 600;
  const net = Math.round(sell - buy - adCost - delivery);
  outEl.textContent = (net >= 0 ? '~' : '') + net.toLocaleString('en-US') + ' دج';
  if (wrapEl) wrapEl.classList.toggle('neg', net < 0);
}

function scrapeStoreFromModal(btn) {
  const target = (btn && btn.dataset && btn.dataset.target) ? btn.dataset.target.trim() : '';
  if (!target) return;
  closeAdModal();
  if (typeof showTab === 'function') showTab('jobs');
  if (typeof setScrapeMode === 'function') setScrapeMode('targeted');
  const qEl = document.getElementById('q');
  if (qEl) {
    qEl.value = target;
    qEl.dispatchEvent(new Event('input', { bubbles: true }));
  }
  if (typeof startEngine === 'function') {
    startEngine();
  }
}

async function followStoreFromModal(btn) {
  if (!btn || !btn.dataset) return;
  const pid = (btn.dataset.page || '').trim();
  const dom = (btn.dataset.domain || '').trim();
  const name = (btn.dataset.name || '').trim();
  btn.disabled = true;
  try {
    if (pid && typeof trackPage === 'function') {
      await trackPage(pid, name);
    } else if (dom && typeof trackDomain === 'function') {
      await trackDomain(dom);
    }
    btn.textContent = '✓ تمت إضافته للمتابعة';
  } catch (_) {
    btn.disabled = false;
  }
}

function analyzeProductWithAI(btn) {
  const dom = (btn && btn.dataset && btn.dataset.domain) ? btn.dataset.domain.trim() : '';
  if (!dom) {
    alert('هذا الإعلان لا يملك دومين متجر محفوظ لتحليله بالذكاء الاصطناعي.');
    return;
  }
  closeAdModal();
  if (typeof analyzeStore === 'function') {
    analyzeStore(dom);
  }
}

function _modalOpportunityRating(a, stateCode, days, activeAds, storesCount) {
  const h = a && a.hunter ? Number(a.hunter.score || 0) : 0;
  if (h >= 80) return 5;
  if (h >= 62) return 4;
  if (h >= 42) return 3;
  if (h >= 22) return 2;
  if (stateCode === 'scaling' || stateCode === 'winner') return activeAds >= 5 || storesCount >= 3 ? 5 : 4;
  if (stateCode === 'passed' || stateCode === 'comeback') return 4;
  if (stateCode === 'paused' || stateCode === 'steady' || stateCode === 'testing') return days >= 10 ? 3 : 2;
  return 1;
}

function _modalVerdictCopy(tone, stateCode, days, activeAds, storesCount) {
  if (tone === 'g') {
    const sub = storesCount >= 6
      ? 'الطلب حقيقي وقوي، لكن المنافسة بدات تزيد — ادخل بسرعة بزاوية مختلفة.'
      : 'الطلب حقيقي ومازال يكبر، والسوق مازال ما تشبعش. فرصة مليحة للدخول.';
    return {
      emoji: '✅',
      title: stateCode === 'scaling' ? 'يستاهل التجربة — بسرعة' : 'منتج رابح ومؤكد',
      desc: sub,
    };
  }
  if (tone === 'b') {
    return {
      emoji: '🔁',
      title: stateCode === 'comeback' ? 'رجع للسوق — موسمي غالباً' : 'كان يربح وتوقف مؤقتاً',
      desc: stateCode === 'comeback'
        ? 'المنتج توقف ثم رجع بإعلانات جديدة — إشارة قوية لعودة الطلب.'
        : 'حقق نتائج سابقاً وتوقف مؤقتاً (ربما نفاد مخزون) — راقب عودته.',
    };
  }
  if (tone === 'r') {
    return {
      emoji: '⛔',
      title: stateCode === 'failed' ? 'تجنّبو — فشل في التجربة' : 'لا تدخل الآن — متوقف',
      desc: `الإعلانات توقفت${days ? ' بعد ' + days + ' يوم' : ''} بدون تجديد — غالباً ما خرجش مع المنافسين.`,
    };
  }
  return {
    emoji: '⏳',
    title: stateCode === 'fading' ? 'راهو يضعف — حذاري' : 'بكري باش نحكمو عليه',
    desc: stateCode === 'fading'
      ? 'عدد الإعلانات النشطة ينقص تدريجياً — تأكد قبل ما تدخل.'
      : `مازال في مرحلة التست أو مستقر (${activeAds} إعلان، ${days} يوم) — احفظو وتابعو أيام قليلة.`,
  };
}

function _modalChecksHtml(a, stateCode, days, activeAds, totalAds, storesCount, delta14d, newSellers7d) {
  const items = [];
  if (storesCount > 1) {
    items.push({ ok: true, html: `<b>${storesCount} متاجر</b> يبيعوه في نفس الوقت` });
  } else {
    items.push({ ok: activeAds >= 3, html: `<b>متجر واحد</b> يبيعو حالياً (${activeAds >= 3 ? 'فرصة مبكرة' : 'بداية اختبار'})` });
  }
  items.push({
    ok: days >= 14,
    html: days >= 14
      ? `أقدم إعلان يخدم منذ <b>${days} يوم</b>`
      : `عمر الإعلان <b>${days} يوم</b> فقط (مزال جديد)`,
  });
  if (delta14d != null && delta14d !== 0) {
    items.push({
      ok: delta14d > 0,
      html: delta14d > 0
        ? `الإعلانات زادت بـ <b>+${delta14d}</b> في آخر 14 يوم`
        : `الإعلانات نقصت بـ <b>${delta14d}</b> في آخر 14 يوم`,
    });
  } else {
    items.push({
      ok: activeAds >= 2,
      html: `<b>${activeAds}</b> إعلان نشط من أصل <b>${totalAds}</b>`,
    });
  }
  if (newSellers7d && newSellers7d > 0) {
    items.push({ ok: false, html: `<b>${newSellers7d}</b> متجر جديد دخل <b>هذا الأسبوع</b>` });
  } else if (a.price_dzd) {
    items.push({ ok: true, html: `سعر البيع معروف: <b>${Number(a.price_dzd).toLocaleString('en-US')} دج</b>` });
  } else {
    items.push({ ok: false, html: 'سعر البيع <b>غير معروف</b> — تحقق من صفحة المتجر' });
  }
  return items.map(it => `<div class="pmodal-check"><span>${it.ok ? '✅' : '⚠️'}</span><span>${it.html}</span></div>`).join('');
}

function _modalSellersHtml(sellers) {
  if (!sellers || !sellers.length) {
    return '<div class="text-xs text-muted py-4 text-center">لا توجد بيانات متاجر لهذا المنتج.</div>';
  }
  return sellers.map((s, idx) => {
    const color = PCARD_STORE_COLORS[idx % PCARD_STORE_COLORS.length];
    const label = s.store_domain || s.page_name || 'متجر';
    const initial = label.replace(/^www\./, '').charAt(0).toUpperCase() || 'M';
    const subParts = [];
    if (s.is_first) subParts.push('أول من بدأ');
    if (s.max_days) subParts.push(`منذ ${s.max_days} يوم`);
    else if (s.first_launch) subParts.push(s.first_launch);
    const priceStr = s.price_dzd ? `${Number(s.price_dzd).toLocaleString('en-US')} دج` : 'سعر غير معروف';
    const vBadge = (window.AdsUI && window.AdsUI.verdictBadge) ? window.AdsUI.verdictBadge(s.stage || 'testing') : '';
    return `<div class="pmodal-seller">
      <div class="lg" style="background:${color}">${escT(initial)}</div>
      <div class="min-w-0">
        <b class="text-sm text-ink truncate block">${escT(label)}</b>
        <small>${escT(subParts.join(' · ') || 'متجر نشط')}</small>
      </div>
      <div class="r">
        <b class="num">${escT(priceStr)}</b>
        <span class="num">${Number(s.ads_count || 1)} إعلان${s.active_ads ? ` (${s.active_ads} نشط)` : ''}</span>
      </div>
      ${vBadge}
    </div>`;
  }).join('');
}

function openAdDetails(adId) {
  pauseCardVideos();
  const a = adCache[String(adId)];
  if (!a) return;
  const reqId = ++_adModalReqId;
  const box = document.getElementById('ad-modal-body');
  if (!box) return;

  const g = a.group || null;
  const h = a.hunter || null;
  lastAdBody = a.body || '';

  const stateCode = inferProductStateCode(a);
  const vInfo = (window.AdsUI && window.AdsUI.verdictInfo) ? window.AdsUI.verdictInfo(stateCode) : { tone: 'a', label: 'تحت التجربة' };
  const badgeHtml = (window.AdsUI && window.AdsUI.verdictBadge) ? window.AdsUI.verdictBadge(stateCode) : '';
  const days = Math.max(a.days_active || 1, g ? (g.max_days || 0) : 0);
  const activeAds = g ? Number(g.active || 0) : (a.is_active ? 1 : 0);
  const totalAds = g ? Number(g.count || 1) : 1;
  const storesCount = Math.max(Number(a.stores_count || 0), a.store_domain ? 1 : 1);
  const title = productTitleFromAd(a);
  const niche = (Array.isArray(a.niches) && a.niches.length) ? (a.niches[0].name || a.niches[0].slug || '') : '';
  const firstLaunch = (g && g.first_launch) ? String(g.first_launch).slice(0, 10) : (a.start_date ? String(a.start_date).slice(0, 10) : '');
  const rating = _modalOpportunityRating(a, stateCode, days, activeAds, storesCount);
  const vCopy = _modalVerdictCopy(vInfo.tone, stateCode, days, activeAds, storesCount);
  const meterHtml = [1, 2, 3, 4, 5].map(i => `<i class="${i <= rating ? 'f' : ''}"></i>`).join('');

  // Media for phone preview
  const sd = proxiedVideo(a.video_sd_url), hd = proxiedVideo(a.video_url);
  const video = sd || hd;
  const img = safeUrl(a.preview_image_url);
  const phoneMedia = video
    ? `<video id="ad-modal-video" src="${video}" controls preload="metadata" playsinline></video>`
    : (img
        ? `<img src="${img}" alt="صورة الإعلان">`
        : `<div class="text-slate-400 text-xs font-bold py-12">لا توجد وسائط</div>`);

  const pageInitial = (a.page_name || a.store_domain || 'A').replace(/^www\./, '').charAt(0).toUpperCase() || 'A';
  const shortPhoneBody = (a.body || '').replace(/\s+/g, ' ').trim().slice(0, 115);
  const adFbUrl = `https://www.facebook.com/ads/library/?id=${encodeURIComponent(a.ad_id || '')}`;
  const storeUrl = safeUrl(a.link_url);
  const downloadHref = hd || sd || img;

  // Profit calculator defaults from product_prices
  const knownPrice = a.price_dzd ? Number(a.price_dzd) : 0;
  const estBuy = knownPrice ? Math.round(knownPrice * 0.33 / 50) * 50 : 0;
  const estAd = knownPrice ? Math.round(knownPrice * 0.18 / 50) * 50 : 0;
  const estProfit = knownPrice ? Math.round(knownPrice - estBuy - estAd - 600) : null;

  // Initial entry window estimate (refined when /detail loads)
  const initWinPct = storesCount <= 2 ? 20 : (storesCount <= 5 ? 42 : (storesCount <= 9 ? 70 : 90));
  const sparkColor = PCARD_TONE_COLOR[vInfo.tone] || '#ee6b2d';
  const initSparkPts = Array.isArray(a.spark) && a.spark.length >= 2 ? a.spark : [activeAds, activeAds];
  const copies = Number(a.collation_count || 1);

  // Admin quick actions (scrape store now / auto-follow)
  const adminTarget = a.store_domain || a.page_id || '';
  const adminBarHtml = (typeof isAdmin === 'function' && isAdmin() && adminTarget) ? `
    <div class="pmodal-admin-bar">
      <span class="text-[11px] font-bold text-muted">أدوات المدير:</span>
      <button type="button" class="pmodal-admin-btn" data-target="${escT(adminTarget)}" onclick="scrapeStoreFromModal(this)">📥 اسحب هذا المتجر الآن</button>
      <button type="button" class="pmodal-admin-btn" data-page="${escT(a.page_id || '')}" data-domain="${escT(a.store_domain || '')}" data-name="${escT(a.page_name || '')}" onclick="followStoreFromModal(this)">👁️ تابعه تلقائياً</button>
    </div>` : '';

  const initSeller = [{
    store_domain: a.store_domain || '',
    page_id: a.page_id || '',
    page_name: a.page_name || a.store_domain || 'متجر',
    ads_count: totalAds,
    active_ads: activeAds,
    first_launch: firstLaunch,
    max_days: days,
    price_dzd: knownPrice || null,
    stage: stateCode,
    is_first: false,
  }];

  const platformsText = (a.publisher_platforms || []).length ? (a.publisher_platforms || []).join(' + ') : 'فيسبوك';
  const foundViaPair = foundViaInfo(a.found_via);

  box.innerHTML = `
    <!-- Phone preview side -->
    <div class="pmodal-phone-side">
      <div class="pmodal-phone">
        <div class="ph-head">
          <div class="lg">${escT(pageInitial)}</div>
          <div class="min-w-0">
            <b class="text-xs text-ink block truncate">${escT(a.page_name || a.store_domain || 'صفحة إعلانية')}</b>
            <small>ممول · 🇩🇿</small>
          </div>
          <span class="ms-auto text-muted text-sm">⋯</span>
        </div>
        ${shortPhoneBody ? `<div class="ph-text">${escT(shortPhoneBody)}${(a.body || '').length > 115 ? '…' : ''}</div>` : ''}
        <div class="ph-media">${phoneMedia}</div>
        <div class="ph-cta">
          <div class="min-w-0">
            <div class="text-[11px] text-muted truncate" dir="ltr" style="text-align:right">${escT(a.store_domain || 'facebook.com')}</div>
            <div class="text-xs font-bold text-ink truncate">${escT(title)}</div>
          </div>
          <span class="ph-cta-btn">${escT(a.cta_text || 'اطلب الآن')}</span>
        </div>
      </div>

      <div class="ph-tools">
        ${downloadHref ? `<a href="${downloadHref}" download target="_blank" rel="noopener">⬇️ تحميل ${video ? 'الفيديو' : 'الصورة'}</a>` : ''}
        ${sd && hd && sd !== hd ? `<button type="button" data-sd="${sd}" data-hd="${hd}" data-q="sd" onclick="switchModalQuality(this)">🎞️ جودة عالية (HD)</button>` : ''}
        ${winStarHtml(a, '')}
        <a href="${adFbUrl}" target="_blank" rel="noopener">↗ مكتبة Meta</a>
        ${storeUrl ? `<a href="${storeUrl}" target="_blank" rel="noopener">🔗 المتجر</a>` : ''}
      </div>
    </div>

    <!-- 4-tab info side -->
    <div class="pmodal-info">
      <div class="pmodal-head">
        <div class="min-w-0 flex-1">
          <h2>${escT(title)}</h2>
          <div class="text-xs text-muted mt-0.5 flex items-center gap-2 flex-wrap">
            ${niche ? `<span>${escT(niche)}</span><span>·</span>` : ''}
            <span>${firstLaunch ? `أول ظهور ${escT(firstLaunch)}` : `عمر الإعلان ${days} يوم`}</span>
            ${h ? `<span>·</span><b class="text-brand-ink num">قوة ${h.score}/100</b>` : ''}
          </div>
        </div>
        ${badgeHtml}
        <button type="button" class="pmodal-close" onclick="closeAdModal()" title="إغلاق">✕</button>
      </div>

      ${adminBarHtml}

      <div class="pmodal-tabs">
        <button type="button" class="on" data-pm-tab="todo" onclick="switchAdModalTab('todo')">🧭 واش نعمل؟</button>
        <button type="button" data-pm-tab="nums" onclick="switchAdModalTab('nums')">📊 الأرقام</button>
        <button type="button" data-pm-tab="copy" onclick="switchAdModalTab('copy')">📝 النص والفيديو</button>
        <button type="button" data-pm-tab="sellers" onclick="switchAdModalTab('sellers')">🏪 شكون يبيعو <span id="pm-sellers-count" class="num text-[11px] bg-soft rounded-full px-1.5 ms-1">${storesCount}</span></button>
      </div>

      <div class="pmodal-tab-body">
        <!-- Tab 1: واش نعمل؟ -->
        <div class="pmodal-pane on" data-pm-pane="todo">
          <div class="pmodal-verdict tone-${vInfo.tone}">
            <div class="big">${vCopy.emoji}</div>
            <div class="flex-1 min-w-0">
              <h3>${escT(vCopy.title)}</h3>
              <p>${escT(vCopy.desc)}</p>
              <div class="pmodal-meter">${meterHtml}</div>
              <small class="block mt-1 font-semibold">قوة الفرصة: ${rating} من 5</small>
            </div>
          </div>

          <div class="pmodal-box">
            <h4>🔍 علاش قلنا هكا؟</h4>
            <div id="pm-checks-grid" class="pmodal-checks">
              ${_modalChecksHtml(a, stateCode, days, activeAds, totalAds, storesCount, null, 0)}
            </div>
          </div>

          <div class="pmodal-box">
            <h4>💰 حساب سريع للربح <span class="text-[11px] font-normal text-muted">— ${knownPrice ? 'من سعر المتجر، بدّل الأرقام حسبك' : 'السعر غير معروف — تقدر تكتب سعر تجريبي'}</span></h4>
            <div class="pmodal-calc">
              <div>
                <small>سعر البيع (دج)</small>
                <input id="pm-sell" type="number" min="0" step="100" value="${knownPrice || ''}" placeholder="غير معروف" oninput="recalcModalProfit()" class="num">
              </div>
              <div>
                <small>الشراء التقريبي</small>
                <input id="pm-buy" type="number" min="0" step="100" value="${estBuy || ''}" placeholder="0" oninput="recalcModalProfit()" class="num">
              </div>
              <div>
                <small>تكلفة الإعلان للطلبية</small>
                <input id="pm-ad" type="number" min="0" step="50" value="${estAd || ''}" placeholder="0" oninput="recalcModalProfit()" class="num">
              </div>
              <div id="pm-profit-wrap" class="hl ${estProfit != null && estProfit < 0 ? 'neg' : ''}">
                <small>ربحك المتوقع (بعد 600 دج توصيل)</small>
                <b id="pm-profit" class="num">${estProfit != null ? `${estProfit >= 0 ? '~' : ''}${estProfit.toLocaleString('en-US')} دج` : 'غير معروف'}</b>
              </div>
            </div>
          </div>

          <div class="pmodal-box">
            <h4>⏳ نافذة الدخول</h4>
            <div class="pmodal-window">
              <span class="text-xs font-bold text-[#1f9d55]">مفتوحة</span>
              <div class="bar"><i id="pm-window-pin" style="right:${initWinPct}%"></i></div>
              <span class="text-xs font-bold text-[#d6453d]">متشبعة</span>
            </div>
            <p id="pm-window-note" class="text-xs text-muted mt-2 mb-0">كي يوصل عدد المتاجر لـ 10 أو أكثر، يولي صعيب تربح بنفس السعر.</p>
          </div>

          <div class="pmodal-box">
            <div class="flex items-center justify-between gap-3 flex-wrap">
              <div>
                <h4 class="mb-1">🤖 الزوايا وكلام الفيديو (بالـ AI)</h4>
                <p class="text-xs text-muted m-0">التحليل بالذكاء الاصطناعي يعمل عند الطلب فقط لتفادي التكلفة التلقائية.</p>
              </div>
              <button type="button" data-domain="${escT(a.store_domain || '')}" onclick="analyzeProductWithAI(this)"
                class="px-3.5 py-2 rounded-xl bg-brand hover:bg-brand-ink text-white text-xs font-bold transition shrink-0">✨ حلّل بالـ AI</button>
            </div>
          </div>
        </div>

        <!-- Tab 2: الأرقام -->
        <div class="pmodal-pane" data-pm-pane="nums">
          <div class="pmodal-kgrid">
            <div class="kpi">
              <div class="kpi-label">🏆 ترتيبو عند المتجر</div>
              <div id="pm-store-rank" class="kpi-value num">…</div>
              <div class="kpi-note">حسب عدد الإعلانات النشطة والمدة</div>
            </div>
            <div class="kpi">
              <div class="kpi-label">⏱ مدة التشغيل</div>
              <div class="kpi-value num">${days} يوم</div>
              <div class="kpi-note">${firstLaunch ? `منذ ${escT(firstLaunch)}` : 'تاريخ الإطلاق غير محدد'}</div>
            </div>
            <div class="kpi">
              <div class="kpi-label">📢 إعلانات نشطة</div>
              <div class="kpi-value num">${activeAds}${totalAds > activeAds ? ` <span class="text-sm font-normal text-muted">/ ${totalAds}</span>` : ''}</div>
              <div id="pm-delta-14d" class="kpi-note">إجمالي إعلانات هذا المنتج</div>
            </div>
            <div class="kpi">
              <div class="kpi-label">🔁 نسخ من نفس الإعلان</div>
              <div class="kpi-value num">${copies}</div>
              <div class="kpi-note">${copies > 1 ? 'المتجر يكرر الإعلان = إشارة ربح' : 'نسخة واحدة مسجلة'}</div>
            </div>
          </div>

          <div class="pmodal-box">
            <h4>📈 عدد الإعلانات يومياً (آخر 21 يوم)</h4>
            <div id="pm-daily-spark">
              <svg class="spark" style="height:96px" data-pts="${escT(initSparkPts.join(','))}" data-color="${escT(sparkColor)}"></svg>
            </div>
          </div>

          <div class="pmodal-box">
            <h4>ℹ️ تفاصيل إضافية</h4>
            <div class="pmodal-checks">
              <div class="pmodal-check">📱 <span>المنصات: <b>${escT(platformsText)}</b></span></div>
              <div class="pmodal-check">${video ? '🎬' : '🖼️'} <span>الوسائط: <b>${video ? 'فيديو' : 'صورة'}</b></span></div>
              <div class="pmodal-check">🛒 <span>الزر: <b>${escT(a.cta_text || 'اطلب الآن')}</b></span></div>
              <div class="pmodal-check">🌐 <span>المتجر: <b dir="ltr">${escT(a.store_domain || a.platform || 'غير محدد')}</b></span></div>
              <div class="pmodal-check">${escT(foundViaPair[1])} <span>المصدر: <b>${escT(foundViaPair[0])}</b></span></div>
              ${a.page_id ? `<div class="pmodal-check">🆔 <span>Page ID: <b class="font-mono">${escT(a.page_id)}</b></span></div>` : ''}
            </div>
          </div>
        </div>

        <!-- Tab 3: النص والفيديو -->
        <div class="pmodal-pane" data-pm-pane="copy">
          <div class="pmodal-box" style="margin-top:0">
            <h4>
              <span>📝 نص الإعلان</span>
              <button type="button" onclick="copyAdText(lastAdBody)" class="ms-auto px-2.5 py-1 rounded-lg border border-line bg-soft hover:bg-brand-soft text-xs font-bold text-ink">📋 نسخ النص</button>
            </h4>
            <div class="pmodal-copybox">${escT(a.body || 'لا يوجد نص مسجل لهذا الإعلان.')}</div>
          </div>

          <div class="pmodal-box">
            <h4>🎬 الفيديو والنسخ</h4>
            <div class="flex flex-wrap gap-2">
              ${downloadHref ? `<a href="${downloadHref}" download target="_blank" rel="noopener" class="px-3 py-2 rounded-xl bg-brand text-white text-xs font-bold hover:bg-brand-ink">⬇️ تحميل ${video ? 'الفيديو' : 'الصورة'}</a>` : ''}
              ${g && g.count > 1 ? `<button type="button" data-key="${escT(g.key)}" data-title="${escT((a.page_name || '') + ' — ' + g.count + ' إعلان لنفس المنتج')}" onclick="closeAdModal(); openGroupModal(this.dataset.key, this.dataset.title)" class="px-3 py-2 rounded-xl border border-line bg-white hover:bg-soft text-xs font-bold text-ink">📦 عرض كل الـ ${g.count} إعلان لهذا المنتج</button>` : ''}
              <button type="button" data-domain="${escT(a.store_domain || '')}" onclick="analyzeProductWithAI(this)" class="px-3 py-2 rounded-xl border border-[#f3c9b3] bg-brand-soft text-brand-ink text-xs font-bold hover:bg-brand hover:text-white">✨ استخراج الزوايا والسكريبت (AI)</button>
            </div>
          </div>

          <div class="pmodal-box">
            <h4>🔎 البحث عن المنشور الأصلي</h4>
            <div class="flex flex-wrap gap-2">
              <button type="button" data-id="${escT(a.ad_id)}" onclick="searchAdOnGoogle(this.dataset.id)" class="px-3 py-1.5 rounded-xl bg-ink text-white text-xs font-bold hover:opacity-90">🔎 جوجل</button>
              <button type="button" data-id="${escT(a.ad_id)}" onclick="searchAdOnBing(this.dataset.id)" class="px-3 py-1.5 rounded-xl border border-line bg-white text-ink text-xs font-bold hover:bg-soft">🅱️ Bing</button>
              <button type="button" data-id="${escT(a.ad_id)}" onclick="copyAdGoogleQuery(this.dataset.id)" class="px-3 py-1.5 rounded-xl border border-line bg-white text-ink text-xs font-bold hover:bg-soft">📋 نسخ الاستعلام</button>
            </div>
          </div>
        </div>

        <!-- Tab 4: شكون يبيعو -->
        <div class="pmodal-pane" data-pm-pane="sellers">
          <div id="pm-sellers-list" class="pmodal-box" style="margin-top:0">
            ${_modalSellersHtml(initSeller)}
          </div>
          <div id="pm-sellers-note" class="pmodal-explain">
            <span>💡</span>
            <div>جاري تحميل مقارنة المتاجر…</div>
          </div>
        </div>
      </div>
    </div>`;

  const modalEl = document.getElementById('ad-modal');
  modalEl.classList.remove('hidden');
  document.body.style.overflow = 'hidden';
  if (window.AdsUI && typeof window.AdsUI.drawSparks === 'function') {
    window.AdsUI.drawSparks(modalEl);
  }

  // Hydrate full product detail asynchronously
  fetch('/api/ads/' + encodeURIComponent(a.ad_id) + '/detail' + adminUserParam('?'))
    .then(r => (r.ok ? r.json() : null))
    .then(d => {
      if (!d || reqId !== _adModalReqId) return;
      const rankEl = document.getElementById('pm-store-rank');
      if (rankEl) {
        rankEl.innerHTML = d.store_rank
          ? `#${Number(d.store_rank)} <span class="text-sm font-normal text-muted">من ${Number(d.store_products_total || d.store_rank)}</span>`
          : '—';
      }
      const deltaEl = document.getElementById('pm-delta-14d');
      if (deltaEl && d.delta_14d != null) {
        if (d.delta_14d > 0) {
          deltaEl.innerHTML = `<span class="delta up">▲ +${Number(d.delta_14d)} في آخر 14 يوم</span>`;
        } else if (d.delta_14d < 0) {
          deltaEl.innerHTML = `<span class="delta down">▼ ${Number(d.delta_14d)} في آخر 14 يوم</span>`;
        } else {
          deltaEl.textContent = 'مستقر خلال آخر 14 يوم';
        }
      }
      const sparkWrap = document.getElementById('pm-daily-spark');
      if (sparkWrap && Array.isArray(d.daily_series) && d.daily_series.length >= 2) {
        sparkWrap.innerHTML = `<svg class="spark" style="height:96px" data-pts="${escT(d.daily_series.join(','))}" data-color="${escT(sparkColor)}"></svg>`;
        if (window.AdsUI && typeof window.AdsUI.drawSparks === 'function') {
          window.AdsUI.drawSparks(sparkWrap);
        }
      }
      const pinEl = document.getElementById('pm-window-pin');
      if (pinEl && d.window_pct != null) {
        pinEl.style.right = `${Math.max(5, Math.min(95, Number(d.window_pct)))}%`;
      }
      const checksEl = document.getElementById('pm-checks-grid');
      if (checksEl) {
        checksEl.innerHTML = _modalChecksHtml(
          a, stateCode, days,
          d.active_ads != null ? d.active_ads : activeAds,
          d.total_ads != null ? d.total_ads : totalAds,
          d.sellers_count || storesCount,
          d.delta_14d,
          d.new_sellers_7d || 0
        );
      }
      const cntEl = document.getElementById('pm-sellers-count');
      if (cntEl && d.sellers_count != null) cntEl.textContent = String(d.sellers_count);
      const listEl = document.getElementById('pm-sellers-list');
      if (listEl && Array.isArray(d.sellers)) {
        listEl.innerHTML = _modalSellersHtml(d.sellers);
      }
      const noteEl = document.getElementById('pm-sellers-note');
      if (noteEl && Array.isArray(d.sellers)) {
        if (d.sellers.length <= 1) {
          noteEl.innerHTML = '<span>💡</span><div>حالياً <b>متجر واحد فقط</b> يبيعو في قاعدتنا — إذا الأرقام قوية فهذي فرصة دخول مبكر قبل ما يدخلو منافسين آخرين.</div>';
        } else {
          const priced = d.sellers.filter(s => s.price_dzd).sort((x, y) => x.price_dzd - y.price_dzd);
          if (priced.length) {
            noteEl.innerHTML = `<span>💡</span><div>أرخص سعر مسجل <b>${Number(priced[0].price_dzd).toLocaleString('en-US')} دج</b> عند <b>${escT(priced[0].store_domain || priced[0].page_name)}</b> — راقب إذا يستمر بهذا السعر.</div>`;
          } else {
            noteEl.innerHTML = `<span>💡</span><div><b>${d.sellers.length} متاجر</b> تبيع نفس المنتج${d.new_sellers_7d ? ` (منهم <b>${d.new_sellers_7d}</b> دخلوا هذا الأسبوع)` : ''}.</div>`;
          }
        }
      }
    })
    .catch(() => {});
}

document.addEventListener('keydown', e => {
  if (e.key === 'Escape') { closeGroupModal(); closeAdModal(); }
});

// Ad data comes from Facebook advertisers (and the extension): treat every
// field as hostile. Text is HTML-escaped; links must be http(s).
function safeUrl(u) {
  const v = String(u == null ? '' : u).trim();
  return /^https?:\/\//i.test(v) ? escT(v) : '';
}
function escAd(a) {
  const out = Object.assign({}, a);
  for (const k of ['ad_id', 'page_id', 'page_name', 'store_domain', 'platform', 'cta_text',
                   'start_date', 'collected_at', 'body']) {
    out[k] = a[k] == null ? a[k] : escT(a[k]);
  }
  out.link_url = safeUrl(a.link_url);
  out.preview_image_url = safeUrl(a.preview_image_url);
  return out;
}

// Which scan first brought the ad in (meta_ads.found_via, see ad_source.py).
const FOUND_VIA = {
  market_daily: ['سحب السوق اليومي', '🗓️', 'bg-sky-50 text-sky-700 border-sky-300'],
  market: ['سحب كل السوق', '🌍', 'bg-teal-50 text-teal-700 border-teal-300'],
  expand: ['توسيع الصفحات', '🔁', 'bg-violet-50 text-violet-700 border-violet-300'],
  check: ['فحص الحالة', '🔎', 'bg-amber-50 text-amber-700 border-amber-300'],
  winning: ['فحص المنتجات الرابحة', '⭐', 'bg-orange-50 text-orange-700 border-orange-300'],
  search: ['بحثك اليدوي', '🙋', 'bg-emerald-50 text-emerald-700 border-emerald-300'],
  target: ['جدولة المنافسين', '⏰', 'bg-fuchsia-50 text-fuchsia-700 border-fuchsia-300'],
  extension: ['الإضافة', '🧩', 'bg-rose-50 text-rose-700 border-rose-300'],
  ingest: ['عامل خارجي', '📡', 'bg-rose-50 text-rose-700 border-rose-300'],
  unknown: ['غير معروف', '❔', 'bg-white text-slate-600 border-slate-200'],
};
function foundViaInfo(code) {
  return FOUND_VIA[code] || FOUND_VIA.unknown;
}
// Algeria date (UTC+1, no DST) of a stored UTC timestamp.
function dzDay(iso) {
  const t = Date.parse(iso || '');
  if (isNaN(t)) return String(iso || '').slice(0, 10);
  return new Date(t + 60 * 60 * 1000).toISOString().slice(0, 10);
}
function dzDateTime(iso) {
  const t = Date.parse(iso || '');
  if (isNaN(t)) return String(iso || '').slice(0, 16).replace('T', ' ');
  return new Date(t + 60 * 60 * 1000).toISOString().slice(0, 16).replace('T', ' ');
}
// "📥 2026-11-28 · توسيع الصفحات": click to show only that source.
function foundViaChipHtml(a) {
  if (!a.first_seen && !a.found_via) return '';
  const [label, icon, tone] = foundViaInfo(a.found_via);
  const day = a.first_seen ? dzDay(a.first_seen) : '';
  return `<button type="button" data-src="${escT(a.found_via || 'unknown')}" onclick="setFoundVia(this.dataset.src)"
    title="أول سحب: ${escT(dzDateTime(a.first_seen))} — المصدر: ${escT(label)} (اضغط لعرض إعلانات هذا المصدر فقط)"
    class="inline-flex items-center gap-1 px-2 py-0.5 rounded-md border text-[10.5px] font-bold ${tone} hover:opacity-90">
    📥 ${day ? `<span class="num">${escT(day)}</span> ·` : ''} ${icon} ${escT(label)}</button>`;
}
// Store platform filter: options come from the platforms that hold ads now,
// with how many ads each has. The chosen value is kept on refresh.
async function loadPlatformOptions() {
  const sel = document.getElementById('platform-filter');
  if (!sel) return;
  try {
    const r = await fetch('/api/ads/platforms');
    if (!r.ok) return;
    const { platforms = [] } = await r.json();
    const keep = sel.value;
    sel.innerHTML = '';
    const all = document.createElement('option');
    all.value = '';
    all.textContent = '🏪 كل المنصات';
    sel.appendChild(all);
    for (const p of platforms) {
      const o = document.createElement('option');
      o.value = p.platform;
      o.textContent = `${p.platform} (${p.count})`;
      sel.appendChild(o);
    }
    sel.value = keep;
  } catch (_e) { /* keep the default option */ }
}
document.addEventListener('DOMContentLoaded', loadPlatformOptions);

function setFoundVia(code) {
  const sel = document.getElementById('found-via');
  if (!sel) return;
  sel.value = (sel.value === code) ? '' : code;
  loadAds();
}

function dzToday() {
  const d = new Date(Date.now() + 60 * 60 * 1000); // Algeria = UTC+1 (no DST)
  return d.toISOString().slice(0, 10);
}
// "يوم" / "يومين" / "3 أيام" / "11 يوم" — Arabic count of days.
function arDays(n) {
  n = Math.max(0, Math.round(Number(n) || 0));
  if (n === 1) return 'يوم';
  if (n === 2) return 'يومين';
  if (n >= 3 && n <= 10) return `${n} أيام`;
  return `${n} يوم`;
}
// Whole Algerian days from an ISO date/time to today (null if unknown).
function daysSince(iso) {
  const d = dzDay(iso);
  if (!/^\d{4}-\d{2}-\d{2}$/.test(d)) return null;
  return Math.max(0, Math.round((Date.parse(dzToday()) - Date.parse(d)) / 86400000));
}
function isNewToday(a) {
  const fs = String((a && a.first_seen) || '').slice(0, 10);
  return !!fs && fs === dzToday();
}

// Video URLs go through our own proxy. The card uses Meta's light SD copy
// when it exists (plays fast on weak connections); HD stays in the modal.
function proxiedVideo(u) {
  return /^https?:\/\//i.test(u || '') ? `/api/video?u=${encodeURIComponent(u)}` : '';
}
function cardVideoSrc(a) {
  return proxiedVideo(a.video_sd_url) || proxiedVideo(a.video_url);
}
// Switches the modal player between SD and HD, keeping the position.
function switchModalQuality(btn) {
  const v = document.getElementById('ad-modal-video');
  if (!v) return;
  const t = v.currentTime || 0;
  const wasPlaying = !v.paused;
  const toHd = btn.dataset.q !== 'hd';
  v.src = toHd ? btn.dataset.hd : btn.dataset.sd;
  v.addEventListener('loadedmetadata', () => {
    v.currentTime = t;
    if (wasPlaying) v.play().catch(() => {});
  }, { once: true });
  btn.dataset.q = toHd ? 'hd' : 'sd';
  btn.textContent = toHd ? '⚡ جودة خفيفة (SD)' : '🎞️ جودة عالية (HD)';
}

function statusCheckSummary(raw) {
  let s = null;
  try { s = raw ? JSON.parse(raw) : null; } catch (e) { s = null; }
  if (!s) return 'لم يُشغَّل بعد.';
  const when = String(s.finished_at || '').slice(0, 16).replace('T', ' ');
  const tail = s.status === 'interrupted' ? ' — توقف بسبب حجب مؤقت وسيُستأنف.' : '';
  return `آخر فحص ${when}: ${s.confirmed || 0} نشط مؤكد · ${s.stopped || 0} توقف · ${s.new || 0} جديد · ${s.requests || 0} طلب${tail}`;
}
async function startStatusCheck(btn) {
  btn.disabled = true;
  try {
    const r = await fetch('/api/status-check/start', { method: 'POST' });
    const d = await r.json().catch(() => ({}));
    alert(d.ok ? (d.queued ? '🔎 أُضيف فحص الحالة إلى قائمة الانتظار.' : '🔎 بدأ فحص الحالة.') : (d.error || 'تعذّر البدء'));
  } finally { btn.disabled = false; }
}

// Plays the ad video inside its card (one card video at a time).
function playCardVideo(btn) {
  pauseCardVideos();
  const box = btn.parentElement;
  const v = document.createElement('video');
  v.src = btn.dataset.src;
  v.controls = true; v.autoplay = true; v.playsInline = true;
  v.className = 'card-video absolute inset-0 w-full h-full object-contain bg-black';
  v.onerror = () => { v.replaceWith(Object.assign(document.createElement('div'), {
    className: 'absolute inset-0 flex items-center justify-center bg-black/70 text-white text-xs font-bold p-3 text-center',
    textContent: 'تعذّر تشغيل الفيديو — جرّب «فتح الإعلان ↗»' })); };
  box.appendChild(v);
  btn.remove();
}
function pauseCardVideos() {
  document.querySelectorAll('video.card-video').forEach(v => { if (!v.paused) v.pause(); });
}

const AR_MONTHS = ['يناير', 'فبراير', 'مارس', 'أبريل', 'ماي', 'جوان', 'جويلية', 'أوت', 'سبتمبر', 'أكتوبر', 'نوفمبر', 'ديسمبر'];
function fmtDayAr(d) {
  const m = /^(\d{4})-(\d{2})-(\d{2})/.exec(String(d || ''));
  return m ? `${parseInt(m[3], 10)} ${AR_MONTHS[parseInt(m[2], 10) - 1]}` : '';
}

// ── Timeline of the ads of one product: launch → stop of each ad ──
function adEndDate(a) {
  const st = new Date(String(a.start_date || '').slice(0, 10) + 'T00:00:00');
  if (isNaN(st)) return null;
  if (a.is_active) return new Date(new Date().toDateString());
  const d = new Date(st); d.setDate(d.getDate() + Math.max(1, a.days_active || 1) - 1);
  return d;
}

function fmtShortDay(d) {
  return d ? `${String(d.getDate()).padStart(2, '0')}/${String(d.getMonth() + 1).padStart(2, '0')}/${String(d.getFullYear()).slice(2)}` : '—';
}

// Summary line + one bar per ad on a shared time axis.
function adTimelineHtml(ads) {
  const rows = (ads || []).map(a => ({a, st: new Date(String(a.start_date || '').slice(0, 10) + 'T00:00:00'), en: adEndDate(a)}))
    .filter(x => !isNaN(x.st) && x.en).sort((x, y) => x.st - y.st);
  if (!rows.length) return '<div class="text-[11px] text-slate-400">لا توجد تواريخ.</div>';
  const t0 = rows[0].st, t1 = new Date(Math.max(...rows.map(r => r.en)));
  const span = Math.max(1, (t1 - t0) / 864e5 + 1);
  const active = rows.filter(r => r.a.is_active).length;
  const longest = Math.max(...rows.map(r => r.a.days_active || 1));
  const bars = rows.slice(0, 40).map(r => {
    const left = ((r.st - t0) / 864e5) / span * 100;
    const width = Math.max(1.5, (((r.en - r.st) / 864e5) + 1) / span * 100);
    const d = r.a.days_active || 1;
    const label = `${fmtShortDay(r.st)} ← ${r.a.is_active ? 'الآن' : fmtShortDay(r.en)} · ${d} يوم`;
    return `<div title="${escT(label)}">
        <div class="text-[10.5px] num ${r.a.is_active ? 'text-emerald-700 font-bold' : 'text-slate-600'}">${escT(label)}</div>
        <div class="relative h-2.5 bg-slate-100 rounded" dir="ltr">
          <div class="absolute top-0 h-2.5 rounded ${r.a.is_active ? 'bg-emerald-500' : 'bg-slate-400'}" style="left:${left.toFixed(2)}%;width:${Math.min(100 - left, width).toFixed(2)}%"></div>
        </div>
      </div>`;
  }).join('');
  return `<div class="space-y-1.5 rounded-lg border border-[#e3ecf8] p-2">
      <div class="text-[11px] font-semibold text-slate-600 leading-relaxed">
        <b class="num">${rows.length}</b> إعلان · <b class="num text-emerald-700">${active}</b> نشط ·
        أول إطلاق <b class="num">${fmtShortDay(t0)}</b> · آخر إطلاق <b class="num">${fmtShortDay(rows[rows.length - 1].st)}</b> ·
        أطولها <b class="num">${longest}</b> يوم</div>
      <div class="flex justify-between text-[10px] text-slate-400 num" dir="ltr"><span>${fmtShortDay(t0)}</span><span>${fmtShortDay(t1)}</span></div>
      <div class="space-y-1 max-h-56 overflow-y-auto">${bars}</div>
      ${rows.length > 40 ? `<div class="text-[10px] text-slate-400">+${rows.length - 40} إعلان آخر في «عرض كل الإعلانات».</div>` : ''}
    </div>`;
}

// Written story of one product's ads, oldest first: launch → run → stop.
function adStoryHtml(ads) {
  const rows = (ads || []).map(a => ({a, st: String(a.start_date || '').slice(0, 10), en: adEndDate(a)}))
    .filter(x => x.st && x.en).sort((x, y) => x.st.localeCompare(y.st));
  if (!rows.length) return '';
  let prevEnd = null;
  const lines = rows.map((r, i) => {
    const gap = (prevEnd && new Date(r.st) > prevEnd) ? Math.round((new Date(r.st) - prevEnd) / 864e5) : null;
    if (r.a.is_active) prevEnd = new Date(8.64e15); else if (!prevEnd || r.en > prevEnd) prevEnd = r.en;
    const d = r.a.days_active || 1;
    const verb = i === 0 ? 'أطلق إعلاناً' : (gap && gap >= 3 ? `بعد <b class="num">${gap}</b> يوم توقف، أطلق إعلاناً جديداً` : 'أطلق إعلاناً آخر');
    const body = String(r.a.body || '').replace(/\s+/g, ' ').trim().slice(0, 60);
    const run = r.a.is_active
      ? `<span class="text-emerald-700 font-bold">ما زال يعمل منذ <b class="num">${d}</b> يوم</span>`
      : `اشتغل <b class="num">${d}</b> يوم ثم <span class="text-rose-700 font-bold">توقف في ${fmtShortDay(r.en)}</span>`;
    return `<li class="leading-relaxed"><span class="num text-slate-500">${fmtShortDay(new Date(r.st + 'T00:00:00'))}</span> — ${verb}${body ? ` «${escT(body)}…»` : ''} — ${run}.</li>`;
  }).join('');
  return `<ol class="text-[12px] text-slate-700 space-y-1 list-none">${lines}</ol>`;
}

async function toggleCardTimeline(btn) {
  const box = btn.nextElementSibling;
  if (!box.classList.contains('hidden')) { box.classList.add('hidden'); return; }
  box.classList.remove('hidden');
  if (box.dataset.loaded) return;
  box.innerHTML = '<div class="text-[11px] text-slate-400">⏳ جاري التحميل...</div>';
  try {
    const r = await fetch('/api/ads/group?key=' + encodeURIComponent(btn.dataset.key) + (typeof adminUserParam === 'function' ? adminUserParam('&') : ''));
    const d = await r.json();
    box.innerHTML = adTimelineHtml(d.ads || []);
    box.dataset.loaded = '1';
  } catch (e) {
    box.innerHTML = `<div class="text-[11px] text-rose-600">خطأ: ${escT(e.message)}</div>`;
  }
}

// ── Phase 3: Mockup-style Product Card (Darija verdict + "علاش؟" + sparkline) ──
const PCARD_STORE_COLORS = ['#2c6e63', '#ee6b2d', '#2f6fde', '#8b4fc9', '#d6453d', '#1f9d55'];
const PCARD_TONE_COLOR = { g: '#1f9d55', b: '#2f6fde', a: '#d98a07', r: '#d6453d', o: '#ee6b2d' };

function productTitleFromAd(raw) {
  const body = String(raw.body || '').replace(/https?:\/\/\S+/g, ' ').replace(/#[^\s#]+/g, ' ');
  const firstLine = body.split(/\r?\n/).map(s => s.trim()).find(s => s.length >= 6);
  if (firstLine) {
    return firstLine.length > 56 ? firstLine.slice(0, 56).trim() + '…' : firstLine;
  }
  return raw.page_name || raw.store_domain || 'منتج بدون عنوان';
}

function productStoresLabel(n) {
  if (n <= 1) return 'متجر واحد';
  if (n === 2) return 'متجرين';
  if (n <= 10) return `${n} متاجر`;
  return `${n} متجر`;
}

function inferProductStateCode(raw) {
  const code = ((raw.group || {}).state || {}).code;
  if (code) return code;
  const g = raw.group || null;
  const active = g ? g.active > 0 : !!raw.is_active;
  const days = Math.max(raw.days_active || 1, g ? (g.max_days || 0) : 0);
  if (!active) return 'ended';
  if (days >= 21) return 'winner';
  if (days <= 7) return 'testing';
  return 'steady';
}

function productWhyDarija(raw, stateCode, days, activeAds, totalAds, storesCount) {
  const rs = (raw.group || {}).restock;
  const stLabel = productStoresLabel(storesCount);
  if (rs && rs.at) {
    return `<b>نجح في التست واستورد</b> — عاود أطلق نفس الإعلان بعد التوقف (${activeAds} نشط).`;
  }
  switch (stateCode) {
    case 'scaling':
      return `<b>${stLabel}</b> ${storesCount > 1 ? 'تبيعو' : 'يبيعو'}، <b>${activeAds}</b> إعلان نشط وأقدم إعلان عمره <b>${days} يوم</b> ومازال يزيد.`;
    case 'winner':
      return `يباع منذ <b>${days} يوم</b> بلا توقف — <b>${activeAds}</b> إعلان نشط عند <b>${stLabel}</b>.`;
    case 'passed':
      return `تجاوز مرحلة التست بنجاح: <b>${days} يوم</b> خدمة و<b>${activeAds}</b> إعلان نشط.`;
    case 'comeback':
      return `توقف ثم <b>رجع بقوة</b> — إشارة طلب موسمي (${activeAds} إعلان نشط الآن).`;
    case 'paused':
      return `كان يربح (${totalAds} إعلان، <b>${days} يوم</b>) وتوقف مؤقتاً — راقب عودته.`;
    case 'testing':
      return `<b>${stLabel}</b> بدأ يجربو منذ <b>${days} يوم</b> (${activeAds} إعلان). بكري باش نحكمو عليه.`;
    case 'fading':
      return `النشاط راهو ينقص عند <b>${stLabel}</b> (${activeAds} من ${totalAds} إعلان مازال يخدم).`;
    case 'stale':
      return `شغّال منذ <b>${days} يوم</b> بلا إعلانات جديدة — ممكن تشبّع.`;
    case 'steady':
      return `<b>${stLabel}</b>، <b>${activeAds}</b> إعلان نشط وعمره <b>${days} يوم</b> (مستقر بلا زيادة جديدة).`;
    case 'failed':
      return `<b>${stLabel}</b> جربوه وحبسو في وقت قصير (${days} يوم) — تجنبو.`;
    case 'ended':
      return `<b>${stLabel}</b> حبسوه كامل${days ? ` بعد <b>${days} يوم</b>` : ''} — لا تدخل الآن.`;
    default:
      return `${stLabel} · <b>${activeAds}</b> إعلان نشط منذ <b>${days} يوم</b>.`;
  }
}

function productStoreDotsHtml(raw, storesCount) {
  const doms = Array.isArray(raw.store_domains) && raw.store_domains.length
    ? raw.store_domains
    : (raw.store_domain ? [raw.store_domain] : []);
  const shown = Math.min(Math.max(doms.length, storesCount, 1), 4);
  let dots = '';
  for (let i = 0; i < shown; i++) {
    const ch = (doms[i] || raw.page_name || 'M').replace(/^www\./, '').charAt(0).toUpperCase() || 'M';
    dots += `<span class="pcard-dot" style="background:${PCARD_STORE_COLORS[i % PCARD_STORE_COLORS.length]}" title="${escT(doms[i] || raw.page_name || '')}">${escT(ch)}</span>`;
  }
  const label = storesCount > 1
    ? productStoresLabel(storesCount)
    : escT(raw.store_domain || raw.page_name || 'متجر واحد');
  return `<div class="pcard-stores">${dots}<small class="ms-2 text-[11.5px] text-muted font-semibold truncate">${label}</small></div>`;
}

function productCardHtml(raw) {
  const a = escAd(raw);
  const g = raw.group || null;
  const stateCode = inferProductStateCode(raw);
  const vInfo = (window.AdsUI && window.AdsUI.verdictInfo) ? window.AdsUI.verdictInfo(stateCode) : { tone: 'a', label: 'تحت التجربة' };
  const badgeHtml = (window.AdsUI && window.AdsUI.verdictBadge) ? window.AdsUI.verdictBadge(stateCode) : '';
  const days = Math.max(raw.days_active || 1, g ? (g.max_days || 0) : 0);
  const activeAds = g ? Number(g.active || 0) : (raw.is_active ? 1 : 0);
  const totalAds = g ? Number(g.count || 1) : 1;
  const storesCount = Math.max(Number(raw.stores_count || 0), raw.store_domain ? 1 : 1);
  const title = productTitleFromAd(raw);
  const niche = (Array.isArray(raw.niches) && raw.niches.length) ? (raw.niches[0].name || raw.niches[0].slug || '') : '';
  const whyHtml = productWhyDarija(raw, stateCode, days, activeAds, totalAds, storesCount);
  const sparkColor = PCARD_TONE_COLOR[vInfo.tone] || '#ee6b2d';
  const sparkHtml = (window.AdsUI && Array.isArray(raw.spark) && raw.spark.length >= 2)
    ? window.AdsUI.sparkline(raw.spark, sparkColor)
    : '';
  const priceText = raw.price_dzd ? `${Number(raw.price_dzd).toLocaleString('en-US')} دج` : 'غير معروف';
  const previewImg = a.preview_image_url || '';
  const videoSrc = cardVideoSrc(raw);
  const menuId = 'admenu-' + String(a.ad_id || '').replace(/[^0-9A-Za-z_-]/g, '');
  const adFbUrl = `https://www.facebook.com/ads/library/?id=${encodeURIComponent(raw.ad_id || '')}`;

  return `<article class="pcard">
    <div class="pcard-thumb">
      <div class="absolute inset-0 flex flex-col items-center justify-center gap-1 text-faint text-[11px] font-semibold">
        <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" class="w-7 h-7 opacity-40"><rect x="3" y="3" width="18" height="18" rx="2"/><circle cx="8.5" cy="8.5" r="1.5"/><path d="M21 15l-5-5L5 21"/></svg>
      </div>
      ${previewImg ? `<img src="${previewImg}" alt="صورة المنتج" loading="lazy" decoding="async" class="absolute inset-0 w-full h-full object-cover" onerror="this.remove()">` : ''}
      ${videoSrc ? `
        <button type="button" data-src="${videoSrc}" onclick="playCardVideo(this)" title="تشغيل الفيديو"
          class="absolute bottom-2.5 left-2.5 z-10 w-9 h-9 rounded-full bg-black/60 hover:bg-black/80 text-white flex items-center justify-center text-sm shadow transition">▶</button>` : ''}
      ${badgeHtml}
      <span class="pcard-days num">${activeAds > 0 ? `${days} يوم` : 'متوقف'}</span>
    </div>

    <div class="pcard-body">
      <div class="flex items-start justify-between gap-2">
        <button type="button" data-id="${a.ad_id}" onclick="openAdDetails(this.dataset.id)"
          class="pcard-title text-right hover:text-brand-ink transition line-clamp-2 flex-1">${escT(title)}</button>
        ${niche ? `<span class="text-[11px] text-muted bg-soft px-2 py-0.5 rounded-full shrink-0">${escT(niche)}</span>` : ''}
      </div>

      <div class="pcard-why">💡 ${whyHtml}</div>

      ${sparkHtml}

      <div class="pcard-stats">
        <div>
          <b class="num">${activeAds}${totalAds > activeAds ? `<span class="text-[11px] font-normal text-muted"> / ${totalAds}</span>` : ''}</b>
          إعلان نشط
        </div>
        <div>
          <b class="num">${escT(priceText)}</b>
          سعر البيع
        </div>
        ${raw.hunter && raw.hunter.score ? `<div class="ms-auto text-left"><b class="num text-brand-ink">${raw.hunter.score}</b>القوة</div>` : ''}
      </div>

      <div class="pcard-foot relative">
        ${productStoreDotsHtml(raw, storesCount)}
        <div class="flex items-center gap-1 shrink-0">
          ${g && g.count > 1 ? `<button type="button" data-key="${escT(g.key)}" data-title="${escT((raw.page_name || '') + ' — ' + g.count + ' إعلان لنفس المنتج')}"
            onclick="openGroupModal(this.dataset.key, this.dataset.title)" title="كل إعلانات المنتج"
            class="pcard-star text-[11px] font-bold text-ink num">📦</button>` : ''}
          ${winStarHtml(raw, 'pcard-star')}
          <button type="button" data-id="${a.ad_id}" onclick="openAdDetails(this.dataset.id)" title="تفاصيل المنتج"
            class="pcard-star text-xs font-bold text-brand-ink">↗</button>
          <button type="button" onclick="toggleAdMenu(event, '${menuId}')" class="pcard-star text-sm font-bold text-muted" title="خيارات إضافية">⋯</button>
        </div>
        <div id="${menuId}" class="ad-menu hidden absolute left-0 bottom-11 w-52 bg-white border border-line rounded-xl shadow-xl p-1.5 z-30 text-xs font-semibold">
          ${quickFilterItems(a)}
          ${a.link_url ? `<a href="${a.link_url}" target="_blank" rel="noopener" class="block text-right px-3 py-2 rounded-lg hover:bg-soft text-ink">فتح المتجر</a>` : ''}
          <a href="${adFbUrl}" target="_blank" rel="noopener" class="block text-right px-3 py-2 rounded-lg hover:bg-soft text-ink">مكتبة إعلانات Meta</a>
          <button type="button" data-text="${a.body || ''}" onclick="copyAdText(this.dataset.text)" class="w-full text-right px-3 py-2 rounded-lg hover:bg-soft text-ink">نسخ نص الإعلان</button>
          ${a.store_domain ? `<button type="button" data-domain="${a.store_domain}" onclick="analyzeStore(this.dataset.domain)" class="w-full text-right px-3 py-2 rounded-lg hover:bg-soft text-ink">تحليل المتجر (AI)</button>` : ''}
          ${a.page_id
            ? `<button type="button" data-page="${a.page_id}" data-name="${a.page_name || ''}" onclick="trackPage(this.dataset.page, this.dataset.name)" class="w-full text-right px-3 py-2 rounded-lg hover:bg-soft text-ink">تتبّع الصفحة</button>`
            : (a.store_domain ? `<button type="button" data-domain="${a.store_domain}" onclick="trackDomain(this.dataset.domain)" class="w-full text-right px-3 py-2 rounded-lg hover:bg-soft text-ink">تتبّع المتجر</button>` : '')}
        </div>
      </div>
    </div>
  </article>`;
}

// Compact ad card: media, who, three numbers, two lines of copy, actions.
// Everything else (keywords, niches, CTA, group stats…) lives in the details modal.
function adCardHtml(raw, opts = {}) {
    const a = escAd(raw);
    const g = (!opts.plain && a.group && a.group.count > 1) ? a.group : null;
    const h = (!opts.plain && raw.hunter) ? raw.hunter : null;
    const tone = g ? groupTone(g.count) : null;
    const days = Math.max(a.days_active || 1, g ? g.max_days : 0);
    const active = g ? g.active > 0 : a.is_active;
    // Stopped: when it stopped (last day seen running) and how long it ran.
    const stoppedAgo = active ? null : daysSince(g ? g.last_stopped : (raw.stopped_at || raw.last_seen_active));
    const stopText = stoppedAgo === null ? '⏸ متوقف'
      : stoppedAgo === 0 ? '⏸ متوقف اليوم' : `⏸ متوقف منذ ${arDays(stoppedAgo)}`;
    const statusText = active
      ? `🟢 يعمل منذ ${arDays(days)}`
      : `${stopText} · اشتغل ${arDays(days)}`;
    const adFbUrl = `https://www.facebook.com/ads/library/?id=${encodeURIComponent(raw.ad_id || '')}`;
    const previewImg = a.preview_image_url || '';
    const videoSrc = cardVideoSrc(raw);
    const iconBtn = 'w-9 h-9 shrink-0 flex items-center justify-center rounded-lg border border-[#d7e3f4] text-[#174ea6] hover:bg-[#eef5ff] transition';
    const menuId = 'admenu-' + String(a.ad_id || '').replace(/[^0-9A-Za-z_-]/g, '');
    const countChip = g
      ? `<span class="px-2.5 py-1 rounded-lg bg-[#EEF4FF] text-[#174EA6] num">${g.count} إعلانات للمنتج</span>`
      : (Number(a.collation_count || 1) > 1
        ? `<span class="px-2.5 py-1 rounded-lg bg-[#EEF4FF] text-[#174EA6] num">${a.collation_count} نسخة</span>` : '');
    const meta = [
      a.start_date ? `<span title="تاريخ الإطلاق">📅 ${fmtDayAr(a.start_date)}</span>` : '',
      `<span title="الأيام النشطة">⏱️ <b class="num text-slate-800">${days}</b> ${days === 1 ? 'يوم' : 'أيام'}</span>`,
      a.domain_total_ads != null ? `<span title="إجمالي إعلانات المتجر">🏪 <b class="num text-slate-800">${a.domain_total_ads}</b></span>` : '',
      isNewToday(a) ? '<span class="px-1.5 rounded bg-emerald-100 text-emerald-700 font-bold" title="سُحب اليوم">🆕</span>' : '',
    ].filter(Boolean).join('');

    return `
    <article class="bg-white border border-[#d7e3f4] rounded-2xl overflow-hidden flex flex-col h-full shadow-[0_6px_18px_rgba(23,43,77,0.05)] hover:shadow-lg hover:-translate-y-0.5 transition duration-200">
      <div class="relative w-full aspect-[16/10] shrink-0 overflow-hidden bg-[#eef3f9] flex items-center justify-center">
        <div class="absolute inset-0 skeleton flex flex-col items-center justify-center gap-1 text-slate-400 text-[11px] font-semibold">
          <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" class="w-7 h-7 opacity-50"><rect x="3" y="3" width="18" height="18" rx="2"/><circle cx="8.5" cy="8.5" r="1.5"/><path d="M21 15l-5-5L5 21"/></svg>
          <span>معاينة الوسائط</span>
        </div>
        ${previewImg ? `<img src="${previewImg}" alt="صورة الإعلان" loading="lazy" decoding="async" class="absolute inset-0 w-full h-full object-cover" onerror="this.remove()">` : ''}
        ${videoSrc ? `
          <button type="button" data-src="${videoSrc}" onclick="playCardVideo(this)" title="تشغيل الفيديو"
            class="absolute inset-0 flex items-center justify-center group">
            <span class="w-14 h-14 rounded-full bg-black/55 group-hover:bg-black/75 text-white flex items-center justify-center text-2xl shadow-lg transition">▶</span>
          </button>` : ''}
        <span class="absolute top-2.5 right-2.5 px-2.5 py-0.5 rounded-full text-[11px] font-bold shadow-sm pointer-events-none ${active ? 'bg-emerald-600 text-white' : 'bg-slate-700 text-white'}">
          ${statusText}
        </span>
        ${g ? `
          <button type="button" data-key="${escT(g.key)}" data-title="${escT((raw.page_name || '') + ' — ' + g.count + ' إعلان لنفس المنتج')}"
            onclick="openGroupModal(this.dataset.key, this.dataset.title)" title="عرض كل إعلانات هذا المنتج"
            class="absolute top-2.5 left-2.5 z-10 px-2.5 py-0.5 rounded-full ${tone.badge} text-white text-[11px] font-bold shadow-sm hover:opacity-90">
            📦 <span class="num">${g.count}</span>
          </button>` : (h ? `
          <span class="absolute top-2.5 left-2.5 px-2.5 py-0.5 rounded-full bg-white/95 text-[#174EA6] text-[11px] font-bold shadow-sm">القوة ${h.score}</span>` : '')}
      </div>

      <div class="p-4 flex flex-col gap-2.5 flex-1">
        <div class="min-w-0">
          <div class="flex items-center justify-between gap-2">
            <h3 class="font-bold text-[14.5px] text-[#102a56] truncate" title="${a.page_name || ''}">${a.page_name || 'صفحة غير معروفة'}</h3>
            ${h && g ? `<span class="shrink-0 text-[10.5px] font-bold text-[#174EA6] bg-[#EEF4FF] px-2 py-0.5 rounded-full">القوة ${h.score}</span>` : ''}
          </div>
          <div class="text-[11.5px] text-slate-500 font-mono truncate mt-0.5" dir="ltr" style="text-align:right" title="${a.store_domain || ''}">${a.store_domain || 'بدون متجر'}</div>
        </div>

        <div class="flex items-center gap-2 flex-wrap text-[11.5px] font-bold">
          ${(!opts.noPrice && a.product_key) ? `<span class="px-2.5 py-1 rounded-lg bg-emerald-50">${priceBadgeHtml(raw)}</span>` : ''}
          ${countChip}
          ${opts.plain ? '' : stateChipHtml(raw)}
        </div>
        ${(opts.plain || typeof profileLineHtml !== 'function') ? '' : profileLineHtml(raw)}

        ${a.body ? `<p class="text-[12.5px] text-slate-600 leading-relaxed line-clamp-2">${escT((raw.body || '').slice(0, 220))}</p>` : ''}
        ${meta ? `<div class="flex items-center gap-3 text-[11px] text-slate-500 flex-wrap">${meta}</div>` : ''}
        ${foundViaChipHtml(raw) ? `<div class="flex">${foundViaChipHtml(raw)}</div>` : ''}

        ${g ? `<div>
          <button type="button" data-key="${escT(g.key)}" onclick="toggleCardTimeline(this)"
            class="text-[11px] font-bold text-[#174ea6] hover:underline">⏱️ مدة كل إعلان (${g.count})</button>
          <div class="ad-timeline hidden mt-2"></div>
        </div>` : ''}

        <div class="mt-auto pt-1.5 flex items-center gap-2 relative">
          <button type="button" data-id="${a.ad_id}" onclick="openAdDetails(this.dataset.id)"
            class="flex-1 h-10 rounded-xl bg-[#174EA6] hover:bg-[#123E85] text-white font-bold text-xs transition">تفاصيل الإعلان</button>
          ${winStarHtml(raw, iconBtn)}
          <button type="button" onclick="toggleAdMenu(event, '${menuId}')" class="${iconBtn} text-base font-bold" title="خيارات إضافية">⋯</button>
          <div id="${menuId}" class="ad-menu hidden absolute left-0 bottom-12 w-52 bg-white border border-slate-200 rounded-xl shadow-xl p-1.5 z-30 text-xs font-semibold">
            ${quickFilterItems(a)}
            ${a.link_url ? `<a href="${a.link_url}" target="_blank" rel="noopener" class="block text-right px-3 py-2 rounded-lg hover:bg-slate-50 text-slate-700">فتح المتجر</a>` : ''}
            <a href="${adFbUrl}" target="_blank" rel="noopener" class="block text-right px-3 py-2 rounded-lg hover:bg-slate-50 text-slate-700">مكتبة إعلانات Meta</a>
            <button type="button" data-text="${a.body || ''}" onclick="copyAdText(this.dataset.text)" class="w-full text-right px-3 py-2 rounded-lg hover:bg-slate-50 text-slate-700">نسخ نص الإعلان</button>
            ${a.store_domain ? `<button type="button" data-domain="${a.store_domain}" onclick="analyzeStore(this.dataset.domain)" class="w-full text-right px-3 py-2 rounded-lg hover:bg-slate-50 text-slate-700">تحليل المتجر (AI)</button>` : ''}
            ${a.page_id
              ? `<button type="button" data-page="${a.page_id}" data-name="${a.page_name || ''}" onclick="trackPage(this.dataset.page, this.dataset.name)" class="w-full text-right px-3 py-2 rounded-lg hover:bg-slate-50 text-slate-700">تتبّع الصفحة</button>`
              : (a.store_domain ? `<button type="button" data-domain="${a.store_domain}" onclick="trackDomain(this.dataset.domain)" class="w-full text-right px-3 py-2 rounded-lg hover:bg-slate-50 text-slate-700">تتبّع المتجر</button>` : '')}
          </div>
        </div>
      </div>
    </article>`;
}

// Product lifecycle state (lifecycle.py): badge + label, the reason on hover.
const STATE_CHIP_TONE = {
  comeback: 'bg-purple-50 text-purple-800', scaling: 'bg-orange-50 text-orange-700',
  winner: 'bg-emerald-100 text-emerald-800', paused: 'bg-amber-50 text-amber-800',
  testing: 'bg-sky-50 text-sky-800', passed: 'bg-teal-50 text-emerald-800', steady: 'bg-yellow-50 text-yellow-700',
  fading: 'bg-rose-50 text-rose-700', stale: 'bg-slate-100 text-slate-600',
  failed: 'bg-slate-100 text-slate-500', ended: 'bg-slate-100 text-slate-500',
};
function stateChipHtml(raw) {
  const st = (raw.group || {}).state || {};
  if (!st.code) return '';
  const tone = STATE_CHIP_TONE[st.code] || 'bg-slate-100 text-slate-600';
  const rs = (raw.group || {}).restock;
  // Tested, stopped, imported, relaunched the same ads: the test won.
  const restock = rs && rs.at
    ? ` <span class="px-2.5 py-1 rounded-lg bg-emerald-100 text-emerald-800" title="${escT(rs.reason || rs.label)}">${escT(rs.badge)} ${escT(rs.label)}</span>`
    : '';
  return `<span class="px-2.5 py-1 rounded-lg ${tone}" title="${escT(st.reason || st.label)}">${escT(st.badge)} ${escT(st.label)}</span>${restock}`;
}

// Quick filters in the card menu: this page, this store, or both together.
function quickFilterItems(a) {
  const pid = String(a.page_id || ''), dom = String(a.store_domain || '');
  if (!pid && !dom) return '';
  const name = String(a.page_name || '');
  const item = (kind, text) => `<button type="button" data-kind="${kind}" data-page="${escT(pid)}" data-domain="${escT(dom)}" data-name="${escT(name)}"
      onclick="quickFilter(this)" class="w-full text-right px-3 py-2 rounded-lg hover:bg-[#eef6ff] text-[#174ea6]">${text}</button>`;
  const out = [];
  if (pid) out.push(item('page', '🔎 إعلانات هذه الصفحة فقط'));
  if (dom) out.push(item('domain', '🔎 إعلانات هذا المتجر فقط'));
  if (pid && dom) out.push(item('advertiser', '🔎 الصفحة + المتجر معاً'));
  if (dom) out.push(`<button type="button" data-domain="${escT(dom)}" onclick="openPixelNetwork(this.dataset.domain)"
      class="w-full text-right px-3 py-2 rounded-lg hover:bg-[#eef6ff] text-[#174ea6]">🕸️ متاجر بنفس البيكسل</button>`);
  return out.join('') + '<div class="my-1 border-t border-slate-100"></div>';
}
function quickFilter(btn) {
  const { kind, page, domain, name } = btn.dataset;
  document.querySelectorAll('.ad-menu').forEach(x => x.classList.add('hidden'));
  const label = kind === 'page' ? (name || page) : kind === 'domain' ? domain : `${name || page} + ${domain}`;
  filterByTarget(null, kind, kind === 'domain' ? domain : page, label, kind === 'advertiser' ? { domain } : null);
  const t = document.getElementById('target-filter-banner');
  if (t) t.scrollIntoView({ behavior: 'smooth', block: 'start' });
}

function toggleAdMenu(e, id) {
    if (e) e.stopPropagation();
    const m = document.getElementById(id);
    if (!m) return;
    const wasHidden = m.classList.contains('hidden');
    document.querySelectorAll('.ad-menu').forEach(x => x.classList.add('hidden'));
    if (wasHidden) m.classList.remove('hidden');
}
document.addEventListener('click', () => {
    document.querySelectorAll('.ad-menu').forEach(x => x.classList.add('hidden'));
});

