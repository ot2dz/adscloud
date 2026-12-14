let liveScrapeState = {
  active: false,
  query: '',
  reported: null,
  scraped: 0,
  scanned: 0,
  stores: 0
};

function updateLiveProgressUI() {
  const box = document.getElementById('live-progress-box');
  if (!liveScrapeState.active && liveScrapeState.scraped === 0 && !liveScrapeState.scanned) {
    box.classList.add('hidden');
    return;
  }
  box.classList.remove('hidden');
  const targetLabel = document.getElementById('live-target-label');
  if (targetLabel) {
    targetLabel.innerText = liveScrapeState.paused
      ? '⏸ متوقف مؤقتًا — الهدف:'
      : (liveScrapeState.active ? 'جاري السحب للهدف:' : 'آخر هدف:');
  }
  document.getElementById('live-target-name').innerText = liveScrapeState.query || 'سحب مباشر';
  document.getElementById('live-scraped').innerText = Number(liveScrapeState.scraped).toLocaleString('en-US');
  document.getElementById('live-stores').innerText = Number(liveScrapeState.stores).toLocaleString('en-US');

  const reported = liveScrapeState.reported;
  // Progress is measured against how many ads were EXAMINED (scanned), not how
  // many were kept, so it reaches 100% even when a launch-date filter keeps a
  // small subset of the day's ads.
  const scanned = liveScrapeState.scanned || liveScrapeState.scraped || 0;

  if (reported && reported > 0) {
    document.getElementById('live-reported').innerText = Number(reported).toLocaleString('en-US') + ' إعلان';
    const rem = Math.max(0, reported - scanned);
    document.getElementById('live-remaining').innerText = Number(rem).toLocaleString('en-US');
    let pct = Math.min(100, Math.round((scanned / reported) * 100));
    if (!liveScrapeState.active) pct = 100;
    document.getElementById('live-percent').innerText = pct + '%';
    document.getElementById('live-progress-fill').style.width = Math.max(4, pct) + '%';
    document.getElementById('live-progress-fill').classList.remove('animate-pulse');
    if (!liveScrapeState.active) {
      document.getElementById('live-status-note').innerText = `✅ اكتمل الفحص — تم حفظ ${liveScrapeState.scraped} إعلاناً مطابقاً.`;
    } else if (pct >= 100) {
      document.getElementById('live-status-note').innerText = '✅ وصل السحب للحد الأقصى أو اكتمل!';
    } else {
      document.getElementById('live-status-note').innerText = `جاري فحص النتائج والتمرير... (${pct}% — فُحص ${scanned})`;
    }
  } else {
    document.getElementById('live-reported').innerText = 'جاري الرصد...';
    document.getElementById('live-remaining').innerText = '-';
    document.getElementById('live-percent').innerText = liveScrapeState.scraped > 0 ? (liveScrapeState.scraped + ' إعلان') : '0%';
    document.getElementById('live-progress-fill').style.width = '100%';
    document.getElementById('live-progress-fill').classList.add('animate-pulse');
    document.getElementById('live-status-note').innerText = 'جاري رصد إجمالي النتائج والتمرير في فيسبوك...';
  }
}


// ── Scrape panel: two modes, smart input, unified launch dates ──
let scrapeMode = 'targeted';
let scrapePreset = 'all';
const DATE_CHIPS = [
  ['all', 'كل الفترات'], ['today', 'اليوم'], ['yesterday', 'أمس'], ['last_7d', 'آخر 7 أيام'],
  ['last_30d', 'آخر 30 يوماً'], ['this_month', 'هذا الشهر'], ['day', 'يوم محدد'], ['custom', 'فترة مخصصة'],
];
let _inspectTimer = null;
let _inspectReq = 0;
let _lastInspect = null;

function relAgoAr(iso) {
  if (!iso) return '';
  const ms = Date.now() - new Date(iso).getTime();
  if (isNaN(ms) || ms < 0) return '';
  const mins = Math.floor(ms / 60000);
  if (mins < 2) return 'الآن';
  if (mins < 60) return `قبل ${mins} د`;
  const hrs = Math.floor(mins / 60);
  if (hrs < 24) return `قبل ${hrs} ساعة`;
  const days = Math.floor(hrs / 24);
  if (days === 1) return 'قبل يوم';
  if (days === 2) return 'قبل يومين';
  if (days <= 10) return `قبل ${days} أيام`;
  return `قبل ${days} يوماً`;
}

function scrapeLines() {
  const el = document.getElementById('q');
  if (!el) return [];
  return String(el.value || '').split(/\r?\n/).map(s => s.trim()).filter(Boolean);
}
const MARKET_ADS_PER_DAY = 3000;   // measured: Arabic launches per day (scanned)
const SCAN_PER_SEC = 6;            // measured from one IP

function detectScrapeInput(v) {
  v = (v || '').trim(); const low = v.toLowerCase();
  if (!v) return { kind: '', value: '' };
  if (low.includes('facebook.com') && low.includes('/ads/library')) return { kind: 'link', value: v };
  if (/^\d{9,20}$/.test(v)) return { kind: 'page', value: v };
  if (low.includes('facebook.com/') || low.includes('fb.com/')) {
    const m = v.match(/(?:id=|view_all_page_id=|page_id=)(\d{6,})/) || v.match(/-(\d{8,})\/?(?:\?|$)/) || v.match(/(\d{9,})/);
    return { kind: 'page', value: m ? m[1] : '' };
  }
  if (!/\s/.test(v) && /^(https?:\/\/)?(www\.)?[a-z0-9-]+(\.[a-z0-9-]+)+(\/\S*)?$/i.test(v)) {
    return { kind: 'domain', value: low.replace(/^https?:\/\//, '').replace(/^www\./, '').split(/[\/?#]/)[0] };
  }
  return { kind: 'keyword', value: v };
}

function todayDZ() {  // YYYY-MM-DD in Algeria (UTC+1)
  return new Date(Date.now() + 3600e3).toISOString().slice(0, 10);
}
function shiftDay(iso, n) { const d = new Date(iso + 'T12:00:00Z'); d.setUTCDate(d.getUTCDate() + n); return d.toISOString().slice(0, 10); }
function scrapeRange() {  // [min, max] as the server will resolve it ('' = no limit)
  const t = todayDZ();
  switch (scrapePreset) {
    case 'today': return [t, t];
    case 'yesterday': { const y = shiftDay(t, -1); return [y, y]; }
    case 'last_7d': return [shiftDay(t, -6), t];
    case 'last_30d': return [shiftDay(t, -29), t];
    case 'this_month': return [t.slice(0, 8) + '01', t];
    case 'day': { const d = document.getElementById('scrape-day').value; return [d, d]; }
    case 'custom': {
      let a = document.getElementById('scrape-custom-min').value, b = document.getElementById('scrape-custom-max').value || a;
      if (a && b && a > b) [a, b] = [b, a];
      return [a, b && b > t ? t : b];
    }
    default: return ['', ''];
  }
}

function setScrapeMode(m) {
  scrapeMode = m;
  const on = 'bg-white text-brand-ink shadow-sm border border-line', off = 'text-muted hover:text-ink';
  const mt = document.getElementById('mode-targeted');
  const mm = document.getElementById('mode-market');
  if (mt) mt.className = 'px-3 py-1.5 rounded-lg transition ' + (m === 'targeted' ? on : off);
  if (mm) mm.className = 'px-3 py-1.5 rounded-lg transition ' + (m === 'market' ? on : off);
  const tb = document.getElementById('targeted-box');
  const mb = document.getElementById('market-box');
  const af = document.getElementById('auto-follow-wrap');
  const cs = document.getElementById('country-select');
  if (tb) tb.classList.toggle('hidden', m !== 'targeted');
  if (mb) mb.classList.toggle('hidden', m !== 'market');
  if (af) af.classList.toggle('hidden', m !== 'targeted');
  if (cs) cs.classList.toggle('hidden', m !== 'targeted');
  if (m === 'market' && scrapePreset === 'all') scrapePreset = 'last_7d';
  renderDateChips(); renderScrapeSummary();
}

function setScrapePreset(p) { scrapePreset = p; renderDateChips(); renderScrapeSummary(); }

function renderDateChips() {
  // Market mode: "all" = no date, from today back until the active ads run out.
  const chips = scrapeMode === 'market'
    ? [...DATE_CHIPS.filter(([k]) => k !== 'all'), ['all', 'كل التواريخ (حتى تنفد)']]
    : DATE_CHIPS;
  const sel = document.getElementById('date-chips');
  if (sel) {
    sel.innerHTML = chips.map(([k, label]) => `<option value="${k}">${label}</option>`).join('');
    if (!chips.some(([k]) => k === scrapePreset)) scrapePreset = chips.length ? chips[0][0] : 'all';
    sel.value = scrapePreset;
  }
  document.querySelectorAll('#date-quick-chips [data-preset]').forEach(btn => {
    btn.classList.toggle('on', btn.dataset.preset === scrapePreset);
  });
  const dayRow = document.getElementById('date-day-row');
  const rngRow = document.getElementById('date-range-row');
  if (dayRow) dayRow.classList.toggle('hidden', scrapePreset !== 'day');
  if (rngRow) rngRow.classList.toggle('hidden', scrapePreset !== 'custom');
  const t = todayDZ();
  for (const id of ['scrape-day', 'scrape-custom-min', 'scrape-custom-max']) {
    const el = document.getElementById(id);
    if (el) el.max = t;
  }
  const sd = document.getElementById('scrape-day');
  if (scrapePreset === 'day' && sd && !sd.value) sd.value = shiftDay(t, -1);
}

function toggleScrapeSummary(force) {
  const box = document.getElementById('scrape-summary');
  if (!box) return;
  const open = force === undefined ? box.classList.contains('hidden') : !!force;
  box.classList.toggle('hidden', !open);
  const btn = document.getElementById('summary-toggle');
  if (btn) btn.className = 'btn-ghost !py-1.5 !px-2.5 text-xs ' +
    (open ? '!bg-brand !text-white !border-brand' : '');
}

function onScrapeInput() {
  _lastInspect = null;
  renderScrapeSummary();
  clearTimeout(_inspectTimer);
  const lines = scrapeLines();
  if (lines.length !== 1) return;
  const raw = lines[0];
  const det = detectScrapeInput(raw);
  if (!det.kind || (det.kind === 'page' && !det.value)) return;
  const reqId = ++_inspectReq;
  _inspectTimer = setTimeout(async () => {
    try {
      const r = await fetch('/api/scrape/inspect?q=' + encodeURIComponent(raw));
      if (!r.ok || reqId !== _inspectReq) return;
      const d = await r.json();
      if (d && d.ok && scrapeLines().length === 1 && scrapeLines()[0] === raw) {
        _lastInspect = d;
        renderScrapeSummary();
      }
    } catch (_e) {}
  }, 260);
}

function toggleLiveDetails() {
  const d = document.getElementById('live-details');
  if (d) d.classList.toggle('hidden');
}

function renderScrapeSummary() {
  const box = document.getElementById('scrape-summary');
  const [a, b] = scrapeRange();
  const when = !a ? 'بدون تقييد تاريخ' : (a === b ? `انطلقت يوم <b>${a}</b>` : `انطلقت من <b>${a}</b> إلى <b>${b}</b>`);
  if (scrapeMode === 'market') {
    if (scrapePreset === 'all') {
      box.innerHTML = '🌍 سيُسحب: <b>كل إعلانات المتاجر العربية النشطة في الجزائر، بلا تاريخ</b>'
        + ' — من اليوم إلى الخلف يوماً بيوم، ويتوقف وحده عندما تنفد الإعلانات (14 يوماً متتالية شبه فارغة).'
        + '<br><span class="text-slate-500">المدة: ساعات على الأرجح (الأيام الحديثة ~10 دقائق لكل خط، القديمة أسرع). يمكنك إيقافه مؤقتاً، وأي سحب يدوي يوقفه مؤقتاً ثم يُكمل.</span>';
      return;
    }
    if (!a) { box.innerHTML = '⚠️ اختر يوماً أو فترة.'; return; }
    const days = Math.round((new Date(b) - new Date(a)) / 864e5) + 1;
    const mins = Math.max(1, Math.round(days * MARKET_ADS_PER_DAY / SCAN_PER_SEC / 60));
    const dur = mins >= 90 ? `~${(mins / 60).toFixed(1)} ساعة` : `~${mins} دقيقة`;
    box.innerHTML = `🌍 سيُسحب: <b>كل إعلانات المتاجر العربية في الجزائر</b> التي ${when}` +
      ` · <b>${days}</b> يوم · ~${(days * MARKET_ADS_PER_DAY).toLocaleString('en-US')} إعلان للفحص · المدة التقديرية <b>${dur}</b> من جهاز واحد` +
      (days > 62 ? '<br><span class="text-rose-700 font-bold">⚠️ الحد الأقصى 62 يوماً.</span>' : '');
    return;
  }
  const lines = scrapeLines();
  const KIND = {
    keyword: ['🔤', 'كلمة مفتاحية', 'text-blue'], page: ['🔗', 'صفحة فيسبوك', 'text-brand-ink'],
    domain: ['🏪', 'متجر', 'text-green'], link: ['🔗', 'رابط مكتبة إعلانات', 'text-amber'],
  };
  const kEl = document.getElementById('q-kind');
  if (!lines.length) { if (kEl) kEl.innerHTML = ''; if (box) box.innerHTML = 'اكتب ما تريد سحبه بالأعلى.'; return; }

  // Multi-line batch preview
  if (lines.length > 1) {
    const counts = { keyword: 0, page: 0, domain: 0, link: 0, invalid: 0 };
    for (const ln of lines) {
      const d = detectScrapeInput(ln);
      if (d.kind === 'page' && !d.value) counts.invalid++;
      else if (d.kind) counts[d.kind]++;
    }
    const parts = [];
    if (counts.keyword) parts.push(`🔤 ${counts.keyword} كلمة`);
    if (counts.page) parts.push(`🔗 ${counts.page} صفحة`);
    if (counts.domain) parts.push(`🏪 ${counts.domain} متجر`);
    if (counts.link) parts.push(`🔗 ${counts.link} رابط مكتبة`);
    if (counts.invalid) parts.push(`<span class="text-red">⚠️ ${counts.invalid} رابط صفحة بدون ID</span>`);
    if (kEl) kEl.innerHTML = `<span class="text-brand-ink">📋 <b>${lines.length} أسطر</b> ستُضاف دفعة واحدة إلى الطابور:</span> ${parts.join(' · ')}`;
    if (box) box.innerHTML = `🔎 سيُضاف <b>${lines.length - counts.invalid}</b> هدفاً إلى طابور السحب — ${when} · المتاجر فقط.`;
    return;
  }

  const { kind, value } = detectScrapeInput(lines[0]);
  if (!kind) { if (kEl) kEl.innerHTML = ''; if (box) box.innerHTML = 'اكتب ما تريد سحبه بالأعلى.'; return; }
  if (kind === 'page' && !value) {
    if (kEl) kEl.innerHTML = '<span class="text-red">⚠️ رابط الصفحة لا يحتوي رقمها (ID) — الصق رقم الصفحة أو رابط «كل إعلانات الصفحة» من مكتبة الإعلانات.</span>';
    if (box) box.innerHTML = ''; return;
  }
  const [ic, name, cls] = KIND[kind];
  const ins = _lastInspect && _lastInspect.kind === kind && _lastInspect.value === value ? _lastInspect : null;
  const labelText = (ins && ins.name) ? `${escT(ins.name)} <span dir="ltr" class="font-mono text-muted">(${escT(value)})</span>`
    : `<span dir="ltr" class="font-mono">${escT(value.length > 70 ? value.slice(0, 70) + '…' : value)}</span>`;
  const extras = [];
  if (ins && ins.last_scraped) extras.push(`آخر سحب ${relAgoAr(ins.last_scraped)}`);
  if (ins && ins.ads_count) extras.push(`${Number(ins.ads_count).toLocaleString('en-US')} إعلان محفوظ`);
  if (ins && ins.followed) extras.push('<span class="text-green">متابَع تلقائياً ✓</span>');
  if (kEl) kEl.innerHTML = `<span class="${cls}">${ic} ${name}: ${labelText}</span>${extras.length ? ` <span class="text-muted">— ${extras.join(' · ')}</span>` : ''}`;
  const exactEl = document.getElementById('exact');
  const what = { keyword: `الإعلانات التي تحتوي «${escT(value)}»${exactEl && exactEl.checked ? ' (عبارة حرفية)' : ''}`,
                 page: 'كل إعلانات هذه الصفحة', domain: `كل الإعلانات التي تذكر المتجر <span dir="ltr">${escT(value)}</span>`,
                 link: 'نتائج رابط مكتبة الإعلانات كما هو (بنفس اللغة والفلاتر)' }[kind];
  if (box) box.innerHTML = `🔎 سيُسحب: ${what} — ${when} · المتاجر فقط` +
    (kind === 'link' && a ? '<br><span class="text-muted">التاريخ المختار يُطبَّق إن لم يحدد الرابط تاريخه.</span>' : '');
}

async function startEngine() {
  const [a, b] = scrapeRange();
  const baseBody = {
    mode: scrapeMode === 'market' ? 'month_days' : 'targeted',
    date_preset: scrapePreset,
    start_date_min: scrapePreset === 'day' ? (document.getElementById('scrape-day')?.value || '') : (document.getElementById('scrape-custom-min')?.value || ''),
    start_date_max: document.getElementById('scrape-custom-max')?.value || '',
  };
  if (scrapeMode === 'market') {
    const body = { ...baseBody };
    if (scrapePreset === 'all') {
      if (!confirm('سحب كل إعلانات المتاجر العربية النشطة في الجزائر بلا تاريخ؟\nيبدأ من اليوم ويرجع يوماً بيوم حتى تنفد الإعلانات — قد يستغرق ساعات.\nيمكنك إيقافه في أي وقت، ويُكمل تلقائياً عند الانقطاع.')) return;
      body.open_ended = true;
    } else {
      if (!a) return alert('اختر يوماً أو فترة');
      const days = Math.round((new Date(b) - new Date(a)) / 864e5) + 1;
      if (!confirm(`سحب كل إعلانات المتاجر العربية في الجزائر لـ ${days} يوم (${a === b ? a : a + ' ← ' + b})؟\nيمكنك إيقافه في أي وقت، ويُكمل تلقائياً عند الانقطاع.`)) return;
    }
    const r = await fetch('/api/start', { method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify(body) });
    const d = await r.json();
    if (!d.ok) return alert('⚠️ ' + (d.error || 'تعذّر بدء السحب'));
    const note = document.getElementById('live-status-note');
    if (note) note.innerText = d.queued ? '🕒 سحب السوق في قائمة الانتظار.' : `🌍 بدأ سحب السوق يوماً بيوم (${d.date_label || ''}).`;
    const box = document.getElementById('live-progress-box');
    if (box) box.classList.remove('hidden');
    loadJobs();
    return;
  }

  const lines = scrapeLines();
  if (!lines.length) return alert('اكتب كلمة أو رابط صفحة أو دومين متجر أو رابط مكتبة إعلانات');
  const country = document.getElementById('country-select')?.value || 'DZ';
  const exact = !!document.getElementById('exact')?.checked;
  const autoFollow = !!document.getElementById('scrape-auto-follow')?.checked;
  const followInterval = parseFloat(document.getElementById('scrape-follow-interval')?.value || '12') || 12;

  const btn = document.getElementById('btn-start');
  if (btn) btn.disabled = true;
  let started = 0, followed = 0;
  const failedLines = [], errors = [];
  let lastResp = null;

  try {
    for (const raw of lines) {
      const body = { ...baseBody, query: raw, country, exact };
      const r = await fetch('/api/start', { method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify(body) });
      const d = await r.json().catch(() => ({ ok: false, error: 'خطأ اتصال' }));
      if (!d.ok) {
        failedLines.push(raw);
        errors.push(`${raw}: ${d.error || 'تعذّر البدء'}`);
        continue;
      }
      started++;
      lastResp = d;
      if (autoFollow) {
        const typ = d.kind === 'link' ? 'custom_url' : d.kind;
        const val = d.value || raw;
        const tr = await fetch('/api/targets', {
          method: 'POST', headers: {'Content-Type': 'application/json'},
          body: JSON.stringify({ type: typ, target_value: val, country, interval_hours: followInterval, skip_initial_scan: true })
        });
        const td = await tr.json().catch(() => ({}));
        if (td.ok) followed++;
      }
    }
  } finally {
    if (btn) btn.disabled = false;
  }

  const qEl = document.getElementById('q');
  if (qEl && started > 0) {
    qEl.value = failedLines.join('\n');
    onScrapeInput();
  }
  const note = document.getElementById('live-status-note');
  const box = document.getElementById('live-progress-box');
  if (started > 0 && note) {
    note.classList.remove('text-rose-700', 'text-red');
    if (lines.length > 1) {
      note.innerText = `✅ أُضيف ${started} من ${lines.length} إلى الطابور` +
        (followed ? ` · وتُوبع ${followed} تلقائياً.` : '.') +
        (failedLines.length ? ` (فشل ${failedLines.length})` : '');
    } else if (lastResp) {
      note.innerText = (lastResp.preempts
        ? '⏸ سيُوقَف سحب السوق مؤقتاً ويبدأ سحبك خلال ثوانٍ.'
        : lastResp.queued
        ? '🕒 السحب في قائمة الانتظار — سيبدأ تلقائياً بعد انتهاء السحب الحالي.'
        : '▶ بدأ السحب.') + (followed ? ' · أُضيف للمتابعة التلقائية ✓' : '');
    }
    if (box) box.classList.remove('hidden');
  }
  if (errors.length && started === 0) {
    alert('⚠️ ' + errors.slice(0, 5).join('\n'));
  }
  loadJobs();
  if (followed && typeof loadJobsFollow === 'function') loadJobsFollow();
}
document.addEventListener('DOMContentLoaded', () => setScrapeMode('targeted'));

// Pause the running scrape: it stops at the next checkpoint and waits in the
// jobs list with a «استئناف» button; resuming continues from the same point.
async function pauseEngine(){
  const note = document.getElementById('live-status-note');
  let d = {};
  try {
    const r = await fetch('/api/pause', { method: 'POST' });
    d = await r.json();
  } catch (_e) {}
  if (note) {
    note.classList.remove('text-rose-700');
    note.innerText = d.ok
      ? '⏸ جارٍ الإيقاف المؤقت… ستجده في «الأوامر» مع زر «استئناف».'
      : ('⚠️ ' + (d.error || 'تعذّر الإيقاف المؤقت'));
  }
  loadJobs();
}
async function stopEngine(){
  const note = document.getElementById('live-status-note');
  if (note) { note.classList.remove('text-rose-700'); note.innerText = '⏹ جارٍ إرسال أمر الإيقاف…'; }
  let d = {};
  try {
    const r = await fetch('/api/stop', { method: 'POST' });
    d = await r.json();
  } catch (_e) {}
  liveScrapeState.paused = false;
  liveScrapeState.active = false;
  setState(false);
  loadJobs();
  if (note) {
    note.innerText = '⏹ تم إرسال أمر الإيقاف' +
      (d.cancelled ? ` — أُلغي ${d.cancelled} مهمة في الانتظار` : '') + '.';
  }
  setTimeout(() => {
    if (!liveScrapeState.active && !liveScrapeState.paused && !liveScrapeState.error) {
      document.getElementById('live-progress-box').classList.add('hidden');
    }
  }, 3000);
}
// ── Selective database reset: choose which sections of ads to delete ──
const RESET_SECTIONS = [
  ['bank', '🛍️ إعلانات الرئيسية (البنك)', 'كل إعلان لا ينتمي لأي قسم آخر من الأقسام أدناه.', true],
  ['competitors', '🎯 إعلانات المنافسين المتتبَّعين', 'إعلانات الصفحات والمتاجر في «تتبع المنافسين».', false],
  ['keywords', '🔍 إعلانات الكلمات المفتاحية المتتبَّعة', 'إعلانات الكلمات المضافة في «تتبع المنافسين».', false],
  ['winning', '🏆 إعلانات المنتجات الرابحة', 'إعلانات المنتجات التي تتابعها في «المنتجات الرابحة».', false],
  ['global', '🌍 السوق الخارجي', 'كل إعلانات تبويب السوق الخارجي.', false],
];

function resetSelection() {
  const sel = {};
  RESET_SECTIONS.forEach(([k]) => { sel[k] = !!document.getElementById('reset-' + k)?.checked; });
  return sel;
}

async function resetRefreshCounts() {
  const out = document.getElementById('reset-summary');
  const go = document.getElementById('reset-go');
  out.textContent = '⏳ جاري الحساب...'; go.disabled = true;
  try {
    const r = await fetch('/api/reset/preview', {method: 'POST', headers: {'Content-Type': 'application/json'},
                                                 body: JSON.stringify(resetSelection())});
    const d = await r.json();
    RESET_SECTIONS.forEach(([k]) => {
      const el = document.getElementById('reset-n-' + k);
      if (el) el.textContent = Number(d[k] || 0).toLocaleString('en-US');
    });
    const n = Number(d.to_delete || 0);
    out.innerHTML = n ? `سيُحذف <b class="text-rose-700">${n.toLocaleString('en-US')}</b> إعلان نهائياً. أي إعلان ينتمي لقسم غير مختار يبقى محمياً.`
                      : 'لا شيء سيُحذف بهذا الاختيار.';
    go.disabled = !n;
    go.dataset.n = n;
  } catch (e) {
    out.textContent = 'خطأ: ' + e.message;
  }
}

function resetAll() {
  document.getElementById('reset-modal')?.remove();
  const rows = RESET_SECTIONS.map(([k, label, help, on]) => `
    <label class="flex items-start gap-3 p-2.5 rounded-xl border border-[#d7e3f4] hover:bg-[#f8fbff] cursor-pointer">
      <input type="checkbox" id="reset-${k}" ${on ? 'checked' : ''} onchange="resetRefreshCounts()" class="mt-1 w-4 h-4 accent-rose-600">
      <span class="flex-1"><span class="font-bold text-slate-800">${label}</span>
        <span class="block text-[11px] text-slate-500 font-semibold">${help}</span></span>
      <span id="reset-n-${k}" class="num text-xs font-bold text-slate-600 bg-slate-100 rounded-lg px-2 py-0.5">…</span>
    </label>`).join('');
  const wrap = document.createElement('div');
  wrap.id = 'reset-modal';
  wrap.className = 'fixed inset-0 z-50 bg-slate-900/40 flex items-center justify-center p-4';
  wrap.onclick = e => { if (e.target === wrap) wrap.remove(); };
  wrap.innerHTML = `<div class="bg-white rounded-2xl shadow-xl w-full max-w-lg p-5 space-y-3 text-sm" dir="rtl">
      <div class="flex items-center justify-between">
        <h3 class="font-extrabold text-[#102a56]">🗑️ مسح القاعدة — اختر ما تريد مسحه</h3>
        <button onclick="document.getElementById('reset-modal').remove()" class="text-slate-400 hover:text-slate-700 font-bold">✕</button>
      </div>
      <div class="space-y-2">${rows}</div>
      <div class="text-[11px] text-slate-500 font-semibold">لا يُحذف أبداً: قائمة المنافسين، قائمة المنتجات الرابحة وملاحظاتها، المستخدمون، الإعدادات، والتقارير.</div>
      <div id="reset-summary" class="p-2.5 rounded-xl bg-slate-50 text-xs font-semibold text-slate-700"></div>
      <div class="flex gap-2 justify-end">
        <button onclick="document.getElementById('reset-modal').remove()" class="px-4 py-2 rounded-xl border border-[#b7c9e2] font-bold text-slate-700 text-xs">إلغاء</button>
        <button id="reset-go" onclick="resetConfirm(this)" disabled class="px-4 py-2 rounded-xl bg-rose-600 hover:bg-rose-700 disabled:opacity-40 text-white font-bold text-xs">مسح المحدد</button>
      </div>
    </div>`;
  document.body.appendChild(wrap);
  resetRefreshCounts();
}

async function resetConfirm(btn) {
  const n = Number(btn.dataset.n || 0);
  if (!n || !confirm(`حذف ${n.toLocaleString('en-US')} إعلان نهائياً؟ لا يمكن التراجع.`)) return;
  btn.disabled = true; btn.textContent = '⏳ جاري المسح...';
  try {
    const r = await fetch('/api/reset', {method: 'POST', headers: {'Content-Type': 'application/json'},
                                         body: JSON.stringify(resetSelection())});
    const d = await r.json();
    if (!r.ok) { alert(d.error || 'فشل المسح'); return; }
    document.getElementById('reset-modal')?.remove();
    alert(`✅ حُذف ${Number(d.deleted || 0).toLocaleString('en-US')} إعلان.`);
    loadStats(); loadAds();
  } finally {
    btn.disabled = false; btn.textContent = 'مسح المحدد';
  }
}
function exportData(f){ window.location = '/api/export/' + f + adminUserParam('?'); }
// ── SSE Events ──
let logLines = [];
function clearLogs() {
  logLines = [];
  const el = document.getElementById('log');
  if (el) el.innerText = '';
}
async function loadServerLogs() {
  try {
    const r = await fetch('/api/status');
    if (r.status === 401) return;
    const s = await r.json();
    if (Array.isArray(s.log) && s.log.length) {
      logLines = s.log.slice(-500);
      const el = document.getElementById('log');
      if (el) { el.innerText = logLines.join('\n'); el.scrollTop = el.scrollHeight; }
    }
  } catch (_e) {}
}
let es = null;
function startEventStream() {
  if (es) return;
  es = new EventSource('/api/stream');
  es.onmessage = onStreamMessage;
}
function onStreamMessage(e) {
  const m = JSON.parse(e.data); const d = m.data || {};
  if (m.type === 'log') {
    let text = String(d.text || '');
    if (!/^\d{2}:\d{2}:\d{2}/.test(text)) {
      text = '[' + new Date().toLocaleTimeString('en-GB') + '] ' + text;
    }
    logLines.push(text); logLines = logLines.slice(-500);
    const el = document.getElementById('log');
    if (el) { el.innerText = logLines.join('\n'); el.scrollTop = el.scrollHeight; }
  } else if (m.type === 'started') {
    liveScrapeState.paused = false;
    setState(true);
    liveScrapeState = { active: true, query: d.query || document.getElementById('q').value.trim(), reported: null, scraped: 0, stores: 0, error: '' };
    updateLiveProgressUI();
  } else if (m.type === 'reported') {
    liveScrapeState.reported = d.reported;
    updateLiveProgressUI();
  } else if (m.type === 'scrape_progress') {
    liveScrapeState.scraped = d.scraped;
    if (d.scanned) liveScrapeState.scanned = d.scanned;
    if (d.reported) liveScrapeState.reported = d.reported;
    if (d.stores) liveScrapeState.stores = d.stores;
    updateLiveProgressUI();
  } else if (m.type === 'slice_update') {
    document.getElementById('live-status-note').innerText =
      `🔄 جاري سحب الشريحة ${d.pass} من ${d.total_passes} (شهر ${d.label}) — تراكمي: ${d.accumulated} إعلان`;
  } else if (m.type === 'ad') {
    liveScrapeState.scraped++;
    adCache[String(d.ad_id)] = d;
    updateLiveProgressUI();
    // Only scrape counters change here. The visible list is refreshed from the
    // server (same filters/sort/page) every few seconds, so nothing unfiltered
    // is ever injected above the user's filtered results.
    scheduleLiveRefresh();
  } else if (m.type === 'progress') {
    loadJobs();
    liveScrapeState.active = true;
    if (d.progress) liveScrapeState.scraped = d.progress;
    if (d.reported) liveScrapeState.reported = d.reported;
    if (d.note) document.getElementById('live-status-note').innerText = d.note;
    updateLiveProgressUI();
  } else if (m.type === 'job') {
    loadJobs();
    loadKeywordChips();
    loadNicheChips();
    if (d.stored) { loadStats(); loadStores(); }
  } else if (m.type === 'error') {
    liveScrapeState.error = d.message || 'خطأ غير معروف';
    const note = document.getElementById('live-status-note');
    note.classList.add('text-rose-700');
    note.innerText = '⚠️ ' + liveScrapeState.error;
    document.getElementById('live-progress-box').classList.remove('hidden');
  } else if (m.type === 'finished') {
    liveScrapeState.active = false;
    setState(false);
    if (d.scraped) liveScrapeState.scraped = d.scraped;
    if (d.reported) liveScrapeState.reported = d.reported;
    if (d.stores) liveScrapeState.stores = d.stores;
    updateLiveProgressUI();
    scheduleLiveRefresh();  // flush the last batch of the run within ~4s
    const note = document.getElementById('live-status-note');
    if (d.status === 'interrupted') {
      note.innerText = `⏸ انقطع الاتصال بعد ${d.scraped} إعلان — التقدم محفوظ وسيُستأنف تلقائياً من نفس النقطة.`;
    } else if (d.status === 'stopped') {
      note.innerText = `⏹ أُوقف السحب. تم حفظ ${d.scraped} إعلاناً.`;
    } else if (d.status === 'failed') {
      note.innerText = `⛔ توقف السحب بسبب خطأ: ${d.error || ''}`;
      note.classList.add('text-rose-700');
    } else if (d.status === 'empty' && d.error) {
      liveScrapeState.error = d.error;
      note.classList.add('text-rose-700');
      note.innerText = '⚠️ ' + d.error;
    } else {
      note.innerText = `✅ اكتمل السحب بنجاح! تم حفظ ${d.scraped} إعلاناً و${d.stores} متجراً.`;
    }
  } else if (m.type === 'paused') {
    liveScrapeState.paused = true;
    const at = new Date(Date.now() + d.delay_min * 60000).toLocaleTimeString('ar-DZ', {hour: '2-digit', minute: '2-digit'});
    document.getElementById('live-progress-box').classList.remove('hidden');
    document.getElementById('live-status-note').innerText =
      `⏸ انقطع السحب بعد ${d.scraped} إعلان. التقدم محفوظ وسيُستأنف تلقائياً من نفس النقطة حوالي الساعة ${at} (محاولة ${d.attempt}/${d.max_attempts}). اضغط «إيقاف» لإلغائه.`;
    loadJobs();
  } else if (m.type === 'done') {
    setState(false);
    loadAds();
    loadKeywordChips();
    loadNicheChips();
    loadStats();
    if (liveScrapeState.error) {
      // Keep the reason visible instead of hiding it after 12s.
      const note = document.getElementById('live-status-note');
      note.classList.add('text-rose-700');
      note.innerText = '⚠️ ' + liveScrapeState.error;
      document.getElementById('live-progress-box').classList.remove('hidden');
      return;
    }
    setTimeout(() => {
      if (!liveScrapeState.active && !liveScrapeState.paused) {
        document.getElementById('live-progress-box').classList.add('hidden');
      }
    }, 12000);
  }
};

function setState(run) {
  const st = document.getElementById('engine-state');
  if (st) {
    st.innerText = run ? 'يعمل الآن…' : 'متوقف';
    st.className = 'text-[11px] px-3 py-1 rounded-full font-bold border shrink-0 ' +
      (run ? 'bg-green-soft text-green border-green/30' : 'bg-soft text-muted border-line');
  }
  const btn = document.getElementById('btn-start');
  // Keep Start enabled so admin can always enqueue more items into the queue.
  if (btn) btn.disabled = false;
}

// The tablet check worker runs beside the scrapes: a small badge, not the bar.
function renderCheckState(c) {
  const el = document.getElementById('check-state');
  if (!el) return;
  el.classList.toggle('hidden', !c);
  if (!c) return;
  el.textContent = `📱 ${c.query || 'فحص'} — يعمل في الخلفية عبر ${c.line === 'scrape' ? 'خط السحب (التابلت متوقف)' : 'التابلت'}`;
  el.title = c.last || '';
}

// Poll engine status periodically (not while the tab is hidden: it resumes,
// and reconciles a finished scrape, as soon as the tab is shown again).
setInterval(async () => {
  if (document.hidden) return;
  try {
    const r = await fetch('/api/status');
    if (!r.ok) return;  // signed out / not allowed: not a scrape error
    const s = await r.json();
    renderCheckState(s.check);
    if (s.running) {
      setState(true);
      liveScrapeState.active = true;
      liveScrapeState.query = s.query || liveScrapeState.query;
      liveScrapeState.scraped = s.scraped || liveScrapeState.scraped;
      liveScrapeState.stores = s.stores || liveScrapeState.stores;
      if (s.scanned) liveScrapeState.scanned = s.scanned;
      if (s.reported) liveScrapeState.reported = s.reported;
      updateLiveProgressUI();
    } else if (liveScrapeState.active) {
      // Engine stopped: reconcile the UI even if the SSE "done" event was missed
      // (e.g. several dashboard tabs sharing the stream).
      liveScrapeState.active = false;
      liveScrapeState.scraped = s.scraped || liveScrapeState.scraped;
      liveScrapeState.stores = s.stores || liveScrapeState.stores;
      if (s.scanned) liveScrapeState.scanned = s.scanned;
      if (s.reported) liveScrapeState.reported = s.reported;
      setState(false);
      updateLiveProgressUI();
      loadAds(); loadStats();
      if (s.error) {
        liveScrapeState.error = s.error;
      }
      setTimeout(() => {
        if (!liveScrapeState.active && !liveScrapeState.paused && !liveScrapeState.error) {
          document.getElementById('live-progress-box').classList.add('hidden');
        }
      }, 12000);
    }
    // Always surface the last reason, even if the SSE "error" event was missed.
    if (s.error && !s.running) {
      const note = document.getElementById('live-status-note');
      if (note) { note.classList.add('text-rose-700'); note.innerText = '⚠️ ' + s.error; }
      const box = document.getElementById('live-progress-box');
      if (box) box.classList.remove('hidden');
    }
  } catch (_e) {}
}, 2500);
