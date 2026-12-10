// Smart search: the user writes the product they want; the AI turns it into
// the ad bank's filters (shown as removable chips) and the bank does the search.
let smartFilters = null;

const SMART_EXAMPLES = [
  'منتج يحل مشكل في الدار، ماشي لبسة، يبيع طول العام، سومتو فوق 3000، ومثبت أنه رابح',
  'منتجات استوردها أصحابها بعد التست في نيش السيارات',
  'منتج موسمي للشتاء يحل مشكل، بين 2000 و 5000 دج',
];

function renderSmartExamples() {
  const box = document.getElementById('smart-examples');
  if (!box) return;
  box.innerHTML = SMART_EXAMPLES.map((t, i) => `<button type="button" onclick="useSmartExample(${i})"
    class="text-[11px] px-2.5 py-1 rounded-lg bg-white border border-indigo-200 text-indigo-900 hover:bg-white">${escT(t)}</button>`).join('');
}
function useSmartExample(i) {
  const el = document.getElementById('smart-q');
  el.value = SMART_EXAMPLES[i];
  runSmartSearch();
}

async function runSmartSearch() {
  const el = document.getElementById('smart-q');
  const q = (el.value || '').trim();
  const msg = document.getElementById('smart-msg');
  if (q.length < 3) { el.focus(); return; }
  const btn = document.getElementById('smart-btn');
  btn.disabled = true; btn.textContent = '⏳ أفهم طلبك…';
  msg.textContent = '';
  try {
    const r = await fetch('/api/smart-search', { method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ q }) });
    const d = await r.json();
    if (!r.ok) { msg.textContent = '⚠️ ' + (d.error || 'تعذّر الفهم'); return; }
    smartFilters = d.filters;
    smartFilters._chips = d.chips || [];
    const cov = d.coverage || {};
    msg.innerHTML = `${d.summary ? '🤖 ' + escT(d.summary) : ''}${cov.products
      ? `<span class="text-slate-500"> · المنتجات المحلَّلة بالذكاء الاصطناعي: ${cov.profiled || 0} من ${cov.products} (يكتمل التحليل تدريجياً)</span>` : ''}`;
    const s = document.getElementById('search');
    if (s) s.value = smartFilters.search || '';
    const sort = document.getElementById('sort-by');
    if (sort && [...sort.options].some(o => o.value === smartFilters.sort)) sort.value = smartFilters.sort;
    renderSmartChips();
    loadAds();
  } catch (_e) {
    msg.textContent = '⚠️ تعذّر الاتصال';
  } finally {
    btn.disabled = false; btn.textContent = '🎯 ابحث';
  }
}

function renderSmartChips() {
  const box = document.getElementById('smart-chips');
  if (!box) return;
  const chips = (smartFilters && smartFilters._chips) || [];
  box.innerHTML = chips.length ? chips.map((c, i) => `<span class="inline-flex items-center gap-1 text-xs font-bold px-2.5 py-1 rounded-lg bg-indigo-600 text-white">
      ${escT(c.label)}<button type="button" onclick="removeSmartChip(${i})" class="opacity-70 hover:opacity-100" title="احذف هذا الشرط">✕</button></span>`).join('')
    + `<button type="button" onclick="clearSmartSearch()" class="text-xs font-bold px-2.5 py-1 rounded-lg border border-slate-300 text-slate-600 hover:bg-white">مسح البحث الذكي</button>`
    : (smartFilters ? '<span class="text-xs text-slate-500">لم أفهم أي شرط — أعد صياغة الطلب.</span>' : '');
}

function removeSmartChip(i) {
  const c = smartFilters._chips[i];
  if (!c) return;
  const v = smartFilters[c.key];
  if (Array.isArray(v)) smartFilters[c.key] = v.filter(x => x !== c.value);
  else if (c.key === 'search') { smartFilters.search = ''; const s = document.getElementById('search'); if (s) s.value = ''; }
  else smartFilters[c.key] = (typeof v === 'boolean') ? false : 0;
  smartFilters._chips.splice(i, 1);
  renderSmartChips();
  loadAds();
}

function clearSmartSearch() {
  smartFilters = null;
  const s = document.getElementById('search');
  if (s) s.value = '';
  document.getElementById('smart-msg').textContent = '';
  renderSmartChips();
  loadAds();
}

// Query params for /api/ads. null = smart search off (the normal filters apply).
function smartParams() {
  if (!smartFilters) return null;
  const f = smartFilters;
  const j = (k, arr) => (arr && arr.length ? `&${k}=${encodeURIComponent(arr.join(','))}` : '');
  return j('ptype', f.ptypes) + j('behavior', f.behaviors) + j('season', f.seasons)
    + j('niche', f.niches) + j('exclude_niche', f.exclude_niches) + j('state', f.states)
    + (f.price_min ? `&price_min=${f.price_min}` : '') + (f.price_max ? `&price_max=${f.price_max}` : '')
    + (f.active_only ? '&active_only=1' : '');
}

// What the AI says the product is, on its card.
function profileLineHtml(raw) {
  const pr = (raw.group || {}).profile;
  if (!pr || !pr.type) return '';
  const parts = [];
  parts.push(pr.type === 'problem' && pr.problem ? `🧩 يحل: ${escT(pr.problem)}` : `🧩 ${escT(pr.type_label)}`);
  if (pr.behavior_label) parts.push(`📆 ${escT(pr.behavior_label)}${pr.season_label ? ' (' + escT(pr.season_label) + ')' : ''}`);
  return `<div class="text-[11.5px] font-bold text-indigo-900 bg-indigo-50 rounded-lg px-2.5 py-1">${parts.join(' · ')}</div>`;
}

document.addEventListener('DOMContentLoaded', renderSmartExamples);
