// Shared UI primitives for AdsCloud (Phase 1+): verdict badges, KPI cards, sparklines.
(function () {
  function esc(s) {
    return String(s == null ? '' : s).replace(/[&<>"']/g, function (c) {
      return { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c];
    });
  }

  // Maps lifecycle.py's 12 states into 4 clear user-facing colors (Darija labels as in mockups).
  var VERDICT_MAP = {
    scaling:  { tone: 'g', label: 'يسكايل',      exact: 'يسكايل (Scaling)',       hint: 'الإعلانات تزيد — يربح، ادخل' },
    winner:   { tone: 'g', label: 'رابح مستمر',  exact: 'رابح مستمر (Winner)',    hint: 'يربح منذ مدة — ادخل' },
    passed:   { tone: 'g', label: 'نجح في التست', exact: 'نجح في التست (Passed)',  hint: 'تجاوز التجربة بنجاح' },

    comeback: { tone: 'b', label: 'رجع',         exact: 'عاد بعد التوقف (Comeback)', hint: 'توقف ثم رجع — غالباً موسمي' },
    paused:   { tone: 'b', label: 'متوقف مؤقتاً', exact: 'رابح متوقف (Paused)',      hint: 'كان يربح وتوقف مؤقتاً' },

    testing:  { tone: 'a', label: 'تحت التجربة', exact: 'تست (Testing)',          hint: 'بكري نحكمو عليه' },
    steady:   { tone: 'a', label: 'شغّال',        exact: 'شغّال بلا تجديد (Steady)', hint: 'مستقر بلا زيادة جديدة' },
    fading:   { tone: 'a', label: 'يضعف',        exact: 'يخفت (Fading)',          hint: 'النشاط ينقص تدريجياً' },
    stale:    { tone: 'a', label: 'قديم',        exact: 'قديم بلا تجديد (Stale)', hint: 'قديم بلا تجديد' },

    failed:   { tone: 'r', label: 'فشل',         exact: 'تست فاشل (Failed)',      hint: 'لا تدخل — فشل في التجربة' },
    ended:    { tone: 'r', label: 'توقف',        exact: 'متوقف (Ended)',          hint: 'المتاجر حبسوه — تجنبو' },
  };

  function verdictInfo(stage) {
    var key = String(stage || '').toLowerCase().trim();
    if (VERDICT_MAP[key]) return VERDICT_MAP[key];
    return { tone: 'a', label: stage || 'تحت التجربة', exact: stage || 'غير محدد', hint: '' };
  }

  function verdictBadge(stage, customLabel) {
    var info = verdictInfo(stage);
    var text = customLabel || info.label;
    var title = info.exact + (info.hint ? ' — ' + info.hint : '');
    return '<span class="v ' + info.tone + '" title="' + esc(title) + '">' + esc(text) + '</span>';
  }

  function sparkline(pts, color) {
    var list = Array.isArray(pts) ? pts : String(pts || '').split(',').map(Number);
    list = list.filter(function (n) { return Number.isFinite(n); });
    if (list.length < 2) return '';
    var c = color || '#ee6b2d';
    return '<svg class="spark" data-pts="' + esc(list.join(',')) + '" data-color="' + esc(c) + '"></svg>';
  }

  function drawSparks(root) {
    var scope = root || document;
    scope.querySelectorAll('svg.spark').forEach(function (svg) {
      var raw = (svg.dataset.pts || '').split(',').map(Number).filter(Number.isFinite);
      if (raw.length < 2) { svg.innerHTML = ''; return; }
      var color = svg.dataset.color || '#ee6b2d';
      var w = 200, h = 34;
      var max = Math.max.apply(null, raw);
      var min = Math.min.apply(null, raw);
      var span = (max - min) || 1;
      var xy = raw.map(function (p, i) {
        return [i * w / (raw.length - 1), h - 3 - ((p - min) / span) * (h - 6)];
      });
      var d = xy.map(function (p, i) {
        return (i ? 'L' : 'M') + p[0].toFixed(1) + ' ' + p[1].toFixed(1);
      }).join(' ');
      svg.setAttribute('viewBox', '0 0 ' + w + ' ' + h);
      svg.setAttribute('preserveAspectRatio', 'none');
      svg.innerHTML =
        '<path d="' + d + ' L' + w + ' ' + h + ' L0 ' + h + 'Z" fill="' + esc(color) + '" opacity=".10"/>' +
        '<path d="' + d + '" fill="none" stroke="' + esc(color) + '" stroke-width="2" vector-effect="non-scaling-stroke"/>';
    });
  }

  function kpiCard(opts) {
    var o = opts || {};
    var deltaClass = o.deltaTone === 'up' ? 'delta up' : (o.deltaTone === 'down' ? 'delta down' : 'delta empty-note');
    var valId = o.id ? ' id="' + esc(o.id) + '"' : '';
    var deltaHtml = o.delta ? '<span class="' + deltaClass + '">' + esc(o.delta) + '</span>' : '';
    var noteHtml = o.note ? '<div class="kpi-note">' + esc(o.note) + '</div>' : '';
    var sparkHtml = o.sparkPts ? '<div class="mt-2">' + sparkline(o.sparkPts, o.sparkColor) + '</div>' : '';
    return (
      '<div class="kpi">' +
        '<div class="kpi-label">' + esc(o.label || '') + '</div>' +
        '<div class="kpi-value num"' + valId + '>' + esc(o.value != null ? o.value : '—') + '</div>' +
        deltaHtml + noteHtml + sparkHtml +
      '</div>'
    );
  }

  window.AdsUI = {
    verdictInfo: verdictInfo,
    verdictBadge: verdictBadge,
    sparkline: sparkline,
    drawSparks: drawSparks,
    kpiCard: kpiCard,
  };
  window.drawSparks = drawSparks;
})();
