// Store pixels: stores sharing a Facebook / TikTok pixel or a Google tag are
// usually one advertiser running several stores.

const PIXEL_KIND = { fb: 'فيسبوك', tt: 'تيك توك', gtm: 'GTM', ga: 'Google' };
const PIXEL_STATUS = {
  found: '✅ قُرئ البيكسل',
  none: '⚪ لا يوجد بيكسل في صفحة المتجر',
  blocked: '🛡️ المتجر يحجب القراءة من السيرفر',
  error: '⚠️ تعذّرت قراءة المتجر',
  shared: '🏢 دومين يستضيف تجاراً كثيرين (لا يُربط بأحد)',
};

function pixelAgo(iso) {
  const n = typeof daysSince === 'function' ? daysSince(iso) : null;
  if (n === null) return '';
  return n === 0 ? 'اليوم' : `منذ ${arDays(n)}`;
}

function pixelChip(p) {
  const tone = (p.platform || p.links === false)
    ? 'border-slate-200 bg-slate-50 text-slate-400 opacity-60'
    : 'border-[#9fbbe0] bg-[#eef6ff] text-[#174ea6]';
  const info = p.links === false;
  const title = p.platform ? 'يظهر في متاجر كثيرة جداً (بيكسل منصة أو وكالة): لا يُستعمل للربط'
    : info ? 'كود جوجل: يُعرض فقط، لا يُستعمل للربط لأن المنصات تضعه في كل متاجرها' : '';
  return `<span title="${title}" class="inline-flex items-center gap-1 px-2 py-0.5 rounded-lg border text-[11px] font-bold ${tone}">
    ${escT(PIXEL_KIND[p.kind] || p.kind)} <span class="font-mono">${escT(p.pixel_id)}</span>${p.count > 1 ? ` · ${p.count} متجر` : ''}</span>`;
}

function closePixelModal() {
  const m = document.getElementById('pixel-modal');
  if (m) { m.classList.add('hidden'); m.classList.remove('flex'); }
}

// A pixel / tag id typed in the lookup box: every store carrying it.
function looksLikePixelId(v) {
  return /^(\d{12,17}|[A-Z0-9]{16,24}|(GTM|G|AW)-[A-Z0-9]{4,12})$/.test(String(v || '').trim().toUpperCase())
    && !String(v).includes('.');
}

async function openPixelSearch(pid) {
  pid = String(pid || '').trim().toUpperCase();
  const m = document.getElementById('pixel-modal');
  document.getElementById('pixel-modal-title').textContent = `🔎 المتاجر التي تستعمل البيكسل ${pid}`;
  const body = document.getElementById('pixel-modal-body');
  body.innerHTML = '<div class="py-10 text-center text-slate-500 font-bold text-sm">… جاري البحث</div>';
  m.classList.remove('hidden'); m.classList.add('flex');
  let d;
  try {
    const r = await fetch('/api/pixels/search?pixel=' + encodeURIComponent(pid));
    d = await r.json();
    if (!r.ok) throw new Error(d.error || r.status);
  } catch (e) {
    body.innerHTML = `<div class="py-10 text-center text-rose-600 font-bold text-sm">تعذّر البحث: ${escT(e.message)}</div>`;
    return;
  }
  const stores = d.stores || [];
  if (!stores.length) {
    body.innerHTML = `<div class="py-10 text-center text-slate-500 font-bold text-sm">لم نجد هذا البيكسل في أي متجر قُرئ حتى الآن.</div>`;
    return;
  }
  const kind = PIXEL_KIND[d.kind] || d.kind;
  const all = stores.map(s => s.domain);
  const parts = [`<div class="px-5 py-3 border-b border-slate-100 flex items-center justify-between gap-3 flex-wrap bg-[#eef6ff]">
      <span class="text-xs font-bold text-[#102a56]">${escT(kind)} · <b class="num">${stores.length}</b> متجر ·
        <span class="num">${stores.reduce((a, s) => a + s.active, 0)}</span> إعلان نشط</span>
      ${all.length <= 80 ? `<button type="button" data-domains="${escT(all.join(','))}" data-label="بيكسل ${escT(d.pixel_id)} (${all.length} متجر)" onclick="filterPixelNetwork(this)"
        class="text-xs px-3 py-1.5 rounded-lg bg-[#174EA6] hover:bg-[#123E85] text-white font-bold">📢 عرض كل إعلاناتها</button>` : ''}</div>`];
  if (d.platform) {
    parts.push(`<div class="px-5 py-2 text-[11px] text-amber-700 bg-amber-50 border-b border-slate-100">
      ⚠️ هذا البيكسل في متاجر كثيرة جداً: غالباً بيكسل منصة أو وكالة، وليس مالكاً واحداً.</div>`);
  }
  parts.push(`<div class="divide-y divide-slate-100">${stores.map(s => pixelStoreRow({ ...s, self: false, via: null })).join('')}</div>`);
  body.innerHTML = parts.join('');
}

async function openPixelNetwork(domain) {
  if (looksLikePixelId(domain)) return openPixelSearch(domain);
  domain = String(domain || '').trim().toLowerCase().replace(/^https?:\/\//, '').replace(/^www\./, '').split(/[/?#]/)[0];
  if (!domain) return;
  if (typeof pauseCardVideos === 'function') pauseCardVideos();
  document.querySelectorAll('.ad-menu').forEach(x => x.classList.add('hidden'));
  const m = document.getElementById('pixel-modal');
  document.getElementById('pixel-modal-title').textContent = `🕸️ شبكة المتجر ${domain}`;
  document.getElementById('pixel-modal-body').innerHTML =
    '<div class="py-10 text-center text-slate-500 font-bold text-sm">… جاري التحميل</div>';
  m.classList.remove('hidden'); m.classList.add('flex');
  try {
    const r = await fetch('/api/pixels/network?domain=' + encodeURIComponent(domain));
    const d = await r.json();
    if (!r.ok) throw new Error(d.error || r.status);
    renderPixelNetwork(d);
  } catch (e) {
    document.getElementById('pixel-modal-body').innerHTML =
      `<div class="py-10 text-center text-rose-600 font-bold text-sm">تعذّر التحميل: ${escT(e.message)}</div>`;
  }
}

function renderPixelNetwork(d) {
  const body = document.getElementById('pixel-modal-body');
  const scan = d.scan || null;
  const status = scan ? (PIXEL_STATUS[scan.status] || scan.status) : '⏳ لم يُقرأ بعد (سيُقرأ تلقائياً قريباً)';
  const when = scan && scan.checked_at ? ` · ${pixelAgo(scan.checked_at)}` : '';
  const scanBtn = isAdmin()
    ? `<button type="button" data-domain="${escT(d.domain)}" onclick="scanPixelNow(this)"
         class="shrink-0 text-xs px-3 py-1.5 rounded-lg bg-white hover:bg-[#eef6ff] text-[#174ea6] border border-[#9fbbe0] font-bold">🔄 اقرأ البيكسل الآن</button>`
    : '';
  const others = (d.stores || []).filter(s => !s.self);
  const all = (d.stores || []).map(s => s.domain);
  const parts = [];
  parts.push(`<div class="flex items-center justify-between gap-3 flex-wrap px-5 py-3 border-b border-slate-100 text-xs">
      <span class="font-bold text-slate-600">${escT(status)}${escT(when)}</span>${scanBtn}</div>`);
  if (scan && scan.status === 'blocked') {
    parts.push(`<div class="px-5 py-2 text-[11px] text-slate-500 border-b border-slate-100">
      المتجر يحمي صفحاته من الزيارات الآلية، ولا نتحايل على هذه الحماية. افتح المتجر من متصفحك إن أردت رؤيته.</div>`);
  }
  if ((d.pixels || []).length) {
    parts.push(`<div class="px-5 py-3 border-b border-slate-100">
      <div class="text-[11px] font-bold text-slate-500 mb-2">البيكسلات</div>
      <div class="flex flex-wrap gap-1.5">${d.pixels.map(pixelChip).join('')}</div></div>`);
  }
  if (others.length) {
    const label = `شبكة ${escT(d.domain)} (${all.length} متجر)`;
    parts.push(`<div class="px-5 py-3 border-b border-slate-100 flex items-center justify-between gap-3 flex-wrap bg-[#eef6ff]">
      <span class="text-xs font-bold text-[#102a56]">🧩 نفس المعلن يعمل على <b class="num">${all.length}</b> متاجر ·
        <span class="num">${d.stores.reduce((a, s) => a + s.active, 0)}</span> إعلان نشط</span>
      <button type="button" data-domains="${escT(all.join(','))}" data-label="${label}" onclick="filterPixelNetwork(this)"
        class="text-xs px-3 py-1.5 rounded-lg bg-[#174EA6] hover:bg-[#123E85] text-white font-bold">📢 عرض كل إعلانات الشبكة</button></div>`);
  } else if (scan && scan.status === 'found') {
    parts.push(`<div class="px-5 py-6 text-center text-slate-500 text-xs font-bold">
      لم نجد متجراً آخر بنفس البيكسل حتى الآن. كلما قُرئت متاجر أكثر تظهر الروابط هنا.</div>`);
  }
  if ((d.stores || []).length) {
    parts.push(`<div class="divide-y divide-slate-100">${d.stores.map(pixelStoreRow).join('')}</div>`);
  }
  body.innerHTML = parts.join('');
}

function pixelStoreRow(s) {
  const pages = (s.pages || []).slice(0, 3).map(p => escT(p.name || p.page_id)).join('، ');
  const via = s.via ? `<span class="text-[10px] text-slate-400">عبر ${escT(PIXEL_KIND[s.via.kind] || s.via.kind)} ${escT(s.via.pixel_id)}</span>` : '';
  const first = s.first_seen ? `أول ظهور ${pixelAgo(s.first_seen)}` : '';
  return `<div class="px-5 py-3 flex items-center justify-between gap-3 ${s.self ? 'bg-amber-50' : ''}">
    <div class="min-w-0">
      <div class="font-bold font-mono text-blue-700 text-sm truncate">${escT(s.domain)}${s.self ? ' <span class="text-[10px] text-amber-700">(هذا المتجر)</span>' : ''}</div>
      <div class="text-[11px] text-slate-500 truncate">${pages ? '📄 ' + pages : ''}</div>
      <div class="text-[11px] text-slate-400">${escT(first)} ${via}</div>
    </div>
    <div class="shrink-0 flex items-center gap-2">
      <span class="text-[11px] font-bold ${s.active ? 'text-emerald-700' : 'text-slate-400'}"><span class="num">${s.active}</span> نشط / <span class="num">${s.ads}</span></span>
      <button type="button" data-domain="${escT(s.domain)}" onclick="filterPixelStore(this.dataset.domain)"
        class="text-[11px] px-2.5 py-1 rounded-lg border border-[#cfe0f5] text-[#174ea6] font-bold hover:bg-[#eef6ff]">إعلاناته</button>
      ${s.self ? '' : `<button type="button" data-domain="${escT(s.domain)}" onclick="openPixelNetwork(this.dataset.domain)"
        class="text-[11px] px-2 py-1 rounded-lg border border-slate-200 text-slate-500 font-bold hover:bg-slate-50" title="شبكة هذا المتجر">🕸️</button>`}
    </div>
  </div>`;
}

async function scanPixelNow(btn) {
  btn.disabled = true;
  const old = btn.textContent;
  btn.textContent = '… جاري القراءة';
  try {
    const r = await fetch('/api/pixels/scan', {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ domain: btn.dataset.domain }),
    });
    const d = await r.json();
    if (!r.ok) throw new Error(d.error === 'busy' ? 'قراءات أخرى جارية، أعد المحاولة بعد لحظات' : (d.error || r.status));
    renderPixelNetwork(d.network);
    if (document.getElementById('pixel-networks')) loadPixelNetworks();
  } catch (e) {
    alert('تعذّرت القراءة: ' + e.message);
    btn.disabled = false;
    btn.textContent = old;
  }
}

function filterPixelNetwork(btn) {
  closePixelModal();
  filterByTarget(null, 'network', btn.dataset.domains, btn.dataset.label);
}
function filterPixelStore(domain) {
  closePixelModal();
  filterByTarget(null, 'domain', domain, domain);
}

async function loadPixelNetworks() {
  const box = document.getElementById('pixel-networks');
  if (!box) return;
  let d;
  try {
    d = await (await fetch('/api/pixels/networks')).json();
  } catch (e) {
    box.innerHTML = '<div class="py-6 text-center text-rose-600 text-xs font-bold">تعذّر التحميل</div>';
    return;
  }
  const c = d.coverage || {};
  const last = d.last_run && d.last_run.at ? ` · آخر دفعة ${pixelAgo(d.last_run.at)}` : '';
  const toggle = isAdmin()
    ? ` · <label class="inline-flex items-center gap-1 cursor-pointer"><input type="checkbox" ${d.enabled ? 'checked' : ''}
         onchange="setPixelScan(this.checked)"> قراءة تلقائية</label>`
    : '';
  document.getElementById('pixel-coverage').innerHTML =
    `قُرئ <b class="num">${c.scanned || 0}</b> من <b class="num">${c.stores || 0}</b> متجر ·
     بيكسل موجود <b class="num">${c.found || 0}</b> · محجوب <b class="num">${c.blocked || 0}</b> ·
     <b class="num">${d.count || 0}</b> شبكة${escT(last)}${toggle}`;
  const nets = d.networks || [];
  box.innerHTML = nets.map(pixelNetworkCard).join('') ||
    `<div class="py-8 text-center text-slate-400 text-xs font-bold">لا توجد شبكات بعد. القراءة تجري تلقائياً على دفعات
      (40 متجراً كل 5 دقائق)، وتظهر الشبكات هنا كلما وُجد متجران بنفس البيكسل.</div>`;
}

function pixelNetworkCard(n) {
  const stores = n.stores || [];
  const names = stores.slice(0, 6).map(s => `<button type="button" data-domain="${escT(s.domain)}" onclick="openPixelNetwork(this.dataset.domain)"
      class="font-mono text-[11px] px-2 py-0.5 rounded-lg border border-[#cfe0f5] text-blue-700 hover:bg-[#eef6ff]">${escT(s.domain)}
      <span class="${s.active ? 'text-emerald-700' : 'text-slate-400'} num">${s.active}</span></button>`).join(' ');
  const more = stores.length > 6 ? `<span class="text-[11px] text-slate-400">+${stores.length - 6}</span>` : '';
  const page = stores.find(s => (s.pages || []).length);
  const who = page ? escT(page.pages[0].name || '') : '';
  const fresh = n.newest ? `أحدث متجر ${pixelAgo(n.newest)}` : '';
  const domains = stores.map(s => s.domain).join(',');
  const label = `شبكة ${who || stores[0].domain} (${stores.length} متجر)`;
  return `<div class="px-4 py-3">
    <div class="flex items-center justify-between gap-3 flex-wrap">
      <div class="text-xs font-bold text-[#102a56]">🧩 ${stores.length} متاجر${who ? ` · ${who}` : ''}
        <span class="text-emerald-700">· ${n.active} نشط</span> <span class="text-slate-400">· ${n.ads} إعلان · ${escT(fresh)}</span></div>
      <button type="button" data-domains="${escT(domains)}" data-label="${escT(label)}" onclick="filterPixelNetwork(this)"
        class="text-[11px] px-2.5 py-1 rounded-lg bg-[#174EA6] hover:bg-[#123E85] text-white font-bold">📢 إعلانات الشبكة</button>
    </div>
    <div class="mt-1.5 flex flex-wrap gap-1.5 items-center">${names}${more}</div>
    <div class="mt-1.5 flex flex-wrap gap-1">${(n.pixels || []).slice(0, 4).map(p => pixelChip(p)).join('')}</div>
  </div>`;
}

async function setPixelScan(on) {
  await fetch('/api/pixels/settings', {
    method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ enabled: on }),
  });
  loadPixelNetworks();
}

// Telegram links: /?pixel_store=<domain> opens that store's network.
(function () {
  const d = new URLSearchParams(location.search).get('pixel_store');
  if (!d) return;
  const go = () => {
    if (typeof currentUser === 'undefined' || !currentUser) { setTimeout(go, 1000); return; }
    openPixelNetwork(d);
  };
  setTimeout(go, 1000);
})();
