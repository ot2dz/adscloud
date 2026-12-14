// Shared sidebar + mockup navigation tag (mockup only).
(function () {
  const active = document.body.dataset.page;
  const items = [
    ['home', 'index.html', '🏠', 'الرئيسية', ''],
    ['winners', 'winners.html', '🔥', 'منتجات رابحة', '128'],
    ['search', 'index.html#search', '🔎', 'ابحث عن منتج', ''],
    ['competitors', 'competitors.html', '🏪', 'المنافسون', ''],
    ['saved', 'saved.html', '⭐', 'محفوظاتي', '14'],
  ];
  const nav = items.map(([k, href, ico, label, count]) =>
    `<a href="${href}" class="${k === active ? 'on' : ''}"><span class="ico">${ico}</span>${label}${count ? `<span class="count">${count}</span>` : ''}</a>`
  ).join('');

  const side = document.createElement('aside');
  side.className = 'side';
  side.innerHTML = `
    <div class="logo"><i>⚡</i><div>AdsCloud<small>استخبارات السوق الجزائري</small></div></div>
    <div class="search-mini">🔎 ابحث… <span style="margin-inline-start:auto;font-size:11px">⌘K</span></div>
    <nav class="nav">${nav}</nav>
    <div class="sep"></div>
    <div class="side-label">مجلداتي</div>
    <a class="folder" href="saved.html">📁 منتجات للتجربة <span style="margin-inline-start:auto">6</span></a>
    <a class="folder" href="saved.html">📁 منافسين نراقبهم <span style="margin-inline-start:auto">5</span></a>
    <a class="folder" href="saved.html" style="color:var(--brand-ink)">＋ مجلد جديد</a>
    <div class="side-foot">
      <div class="plan"><b>⚡ افتح كل المنتجات</b><span>تشوف 3 منتجات مجاناً كل يوم</span></div>
      <div class="user"><div class="avatar">ع</div><div><b>عثمان</b><small>الخطة المجانية</small></div><span style="margin-inline-start:auto;color:var(--faint)">⚙️</span></div>
    </div>`;
  document.querySelector('.app').prepend(side);

  const tag = document.createElement('div');
  tag.className = 'mock-tag';
  tag.innerHTML = 'نموذج تصوري · <a href="index.html">الرئيسية</a><a href="winners.html">الرابحة</a><a href="ad.html">التفاصيل</a><a href="competitors.html">المنافسون</a><a href="saved.html">المحفوظات</a>';
  document.body.appendChild(tag);
})();

// Tiny sparkline helper: <svg class="spark" data-pts="1,3,2,5"></svg>
window.drawSparks = () => document.querySelectorAll('svg.spark').forEach(svg => {
  const pts = svg.dataset.pts.split(',').map(Number);
  const color = svg.dataset.color || '#ee6b2d';
  const w = 200, h = 34, max = Math.max(...pts), min = Math.min(...pts);
  const xy = pts.map((p, i) => [i * w / (pts.length - 1), h - 3 - (p - min) / ((max - min) || 1) * (h - 6)]);
  const d = xy.map((p, i) => (i ? 'L' : 'M') + p[0].toFixed(1) + ' ' + p[1].toFixed(1)).join(' ');
  svg.setAttribute('viewBox', `0 0 ${w} ${h}`);
  svg.setAttribute('preserveAspectRatio', 'none');
  svg.innerHTML = `<path d="${d} L${w} ${h} L0 ${h}Z" fill="${color}" opacity=".10"/><path d="${d}" fill="none" stroke="${color}" stroke-width="2" vector-effect="non-scaling-stroke"/>`;
});
window.drawSparks();
