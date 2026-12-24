# -*- coding: utf-8 -*-
"""Generate a static local HTML review page for manual visual search labeling (Task 8 / Task 2).

Usage:
    # Query top-10 review (exports eval/labels.json):
    python tools/eval_review.py --input eval/candidates.json --output eval/review.html

    # Negative-pair audit for model benchmark (exports eval/neg_audit.json):
    python tools/eval_review.py --mode neg-audit --input eval/neg_pairs.json --output eval/neg_audit.html

Static HTML only (opens directly in any local browser; never deployed).
"""
from __future__ import annotations

import argparse
import html
import json
from pathlib import Path

_HTML_TEMPLATE = """<!doctype html>
<html lang="ar" dir="rtl">
<head>
<meta charset="utf-8">
<title>{title}</title>
<style>
  body {{ font-family: system-ui, -apple-system, sans-serif; background:#0f172a; color:#e2e8f0; margin:0; padding:16px; }}
  header {{ position:sticky; top:0; background:#1e293b; padding:12px 16px; border-radius:10px; display:flex; gap:12px; align-items:center; justify-content:space-between; z-index:10; margin-bottom:16px; }}
  button {{ cursor:pointer; border:0; border-radius:8px; padding:8px 14px; font-weight:600; }}
  .btn-export {{ background:#22c55e; color:#052e16; }}
  .btn-same {{ background:#14532d; color:#bbf7d0; }}
  .btn-same.active {{ background:#22c55e; color:#052e16; }}
  .btn-diff {{ background:#7f1d1d; color:#fecaca; }}
  .btn-diff.active {{ background:#ef4444; color:#fff; }}
  .card {{ background:#1e293b; border-radius:12px; padding:14px; margin-bottom:16px; }}
  .pair-grid {{ display:grid; grid-template-columns:repeat(auto-fill, minmax(220px, 1fr)); gap:12px; margin-top:10px; }}
  .cand {{ background:#0f172a; border:1px solid #334155; border-radius:10px; padding:8px; display:flex; flex-direction:column; gap:6px; }}
  .cand img, .query-img {{ width:100%; height:200px; object-fit:contain; background:#fff; border-radius:6px; }}
  .query-row {{ display:flex; gap:14px; align-items:center; flex-wrap:wrap; }}
  .query-img {{ width:180px; height:180px; }}
  .meta {{ font-size:12px; color:#94a3b8; }}
  .badge {{ display:inline-block; padding:2px 8px; border-radius:999px; font-size:11px; background:#334155; color:#f8fafc; }}
  .actions {{ display:flex; gap:6px; margin-top:auto; }}
  .actions button {{ flex:1; padding:6px; font-size:12px; }}
</style>
</head>
<body>
<header>
  <div>
    <strong>{title}</strong>
    <span id="progress" class="meta" style="margin-right:12px"></span>
  </div>
  <button class="btn-export" onclick="exportLabels()">حفظ الوسوم ({export_name})</button>
</header>
<div id="app"></div>
<script>
const MODE = {mode_json};
const DATA = {data_json};
const LABELS = {{}};

function keyOf(a, b) {{ return a + "::" + b; }}

function setLabel(k, val, btn) {{
  LABELS[k] = val;
  const p = btn.parentElement;
  p.querySelectorAll("button").forEach(b => b.classList.remove("active"));
  btn.classList.add("active");
  updateProgress();
}}

function updateProgress() {{
  const total = MODE === "neg-audit"
    ? DATA.length
    : DATA.reduce((s, q) => s + (q.results || []).length, 0);
  const done = Object.keys(LABELS).length;
  document.getElementById("progress").textContent = `تم وسم ${{done}} / ${{total}}`;
}}

function render() {{
  const root = document.getElementById("app");
  if (MODE === "neg-audit") {{
    DATA.forEach((p, idx) => {{
      const k = p.pair_id || String(idx);
      const div = document.createElement("div");
      div.className = "card";
      div.innerHTML = `
        <div class="meta">زوج #${{idx + 1}} · النيش: <span class="badge">${{p.niche || "-"}}</span> · ${{p.ad_a}} ↔ ${{p.ad_b}}</div>
        <div class="pair-grid" style="grid-template-columns:1fr 1fr; max-width:560px">
          <div class="cand"><img src="${{p.img_a}}"><div class="meta">${{p.store_a || ""}} · ${{(p.body_a || "").slice(0, 70)}}</div></div>
          <div class="cand"><img src="${{p.img_b}}"><div class="meta">${{p.store_b || ""}} · ${{(p.body_b || "").slice(0, 70)}}</div></div>
        </div>
        <div class="actions" style="max-width:560px; margin-top:10px">
          <button class="btn-diff" onclick="setLabel('${{k}}','different',this)">مختلف (سلبي صحيح)</button>
          <button class="btn-same" onclick="setLabel('${{k}}','same_product',this)">نفس المنتج (استبعاد/نقل)</button>
        </div>`;
      root.appendChild(div);
    }});
  }} else {{
    DATA.forEach((q, idx) => {{
      const div = document.createElement("div");
      div.className = "card";
      const cands = (q.results || []).map(r => {{
        const k = keyOf(q.query_id, r.ad_id);
        return `
          <div class="cand">
            <img src="${{r.img_src || r.media_url || ''}}">
            <div><span class="badge">${{r.match_level || ''}}</span> <strong>${{r.similarity}}</strong></div>
            <div class="meta">${{r.store_domain || r.page_name || ''}} · ${{r.ad_id}}</div>
            <div class="actions">
              <button class="btn-same" onclick="setLabel('${{k}}','same_product',this)">نفس المنتج</button>
              <button class="btn-diff" onclick="setLabel('${{k}}','different',this)">مختلف</button>
            </div>
          </div>`;
      }}).join("");
      div.innerHTML = `
        <div class="query-row">
          <img class="query-img" src="${{q.query_img}}">
          <div>
            <div><strong>استعلام #${{idx + 1}}: ${{q.query_id}}</strong></div>
            <div class="meta">الشريحة: <span class="badge">${{q.slice || 'in_bank'}}</span> · حالة صعبة: <span class="badge">${{q.hard_case || 'none'}}</span></div>
            <div class="meta">${{q.note || ''}}</div>
          </div>
        </div>
        <div class="pair-grid">${{cands}}</div>`;
      root.appendChild(div);
    }});
  }}
  updateProgress();
}}

function exportLabels() {{
  const blob = new Blob([JSON.stringify(LABELS, null, 2)], {{type: "application/json"}});
  const a = document.createElement("a");
  a.href = URL.createObjectURL(blob);
  a.download = {export_name_json};
  a.click();
}}

render();
</script>
</body>
</html>
"""


def generate_review_html(items: list[dict], output_path: Path, *, mode: str = "eval") -> Path:
    """Write a self-contained local HTML review file."""
    title = (
        "تدقيق الأزواج السلبية — AdsCloud Visual Search"
        if mode == "neg-audit"
        else "وسم نتائج التقييم — AdsCloud Visual Search"
    )
    export_name = "neg_audit.json" if mode == "neg-audit" else "labels.json"
    html_text = _HTML_TEMPLATE.format(
        title=html.escape(title),
        export_name=html.escape(export_name),
        export_name_json=json.dumps(export_name),
        mode_json=json.dumps(mode),
        data_json=json.dumps(items, ensure_ascii=False),
    )
    output_path.parent.mkdir(parents=True, exist_ok=True)
    output_path.write_text(html_text, encoding="utf-8")
    return output_path


def main() -> None:
    ap = argparse.ArgumentParser(description="Generate local HTML review tool for visual search labeling.")
    ap.add_argument("--mode", choices=("eval", "neg-audit"), default="eval")
    ap.add_argument("--input", required=True, help="JSON file of queries+top10 or negative pairs")
    ap.add_argument("--output", default="eval/review.html", help="Output HTML file path")
    args = ap.parse_args()
    items = json.loads(Path(args.input).read_text(encoding="utf-8"))
    out = generate_review_html(items, Path(args.output), mode=args.mode)
    print(f"Wrote {out} ({len(items)} items)")


if __name__ == "__main__":
    main()
