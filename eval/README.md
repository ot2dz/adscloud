# التقييم اليدوي ومعايرة العتبات (`eval/`)

هذا المجلد خاص بتقييم جودة البحث البصري ومعايرة عتبات `T_EXACT` و`T_SAME` و`T_SIMILAR`.

## إضافة صور الجملة الحقيقية من المستخدم (≥ 30 صورة)

1. ضع صور الجملة (من `hnaya.me` أو قنوات Telegram أو الهاتف) داخل `eval/queries/` بامتداد `.jpg` أو `.png` أو `.webp`.
2. شغّل التقييم لتوليد أعلى 10 نتائج لكل استعلام:
   ```bash
   python tools/visual_eval.py --queries-dir eval/queries --export-candidates eval/candidates.json
   ```
3. ولّد صفحة الوسم المحلية وافتحها في المتصفح (محلية فقط، لا تُنشر):
   ```bash
   python tools/eval_review.py --input eval/candidates.json --output eval/review.html
   ```
4. ضع علامة **نفس المنتج** أو **مختلف** على النتائج (مع اعتبار «نفس المنتج عند معلن آخر» = **نفس المنتج**)، ثم اضغط **حفظ الوسوم (`labels.json`)** واحفظ الملف في `eval/labels.json`.
5. أعد حساب المقاييس والعتبات:
   ```bash
   python tools/visual_eval.py --labels eval/labels.json --report-json eval/eval_report.json
   ```

## ملاحظات

- الصور المؤقتة (`eval/cache/` و`eval/queries/`) وملفات HTML المولّدة لا تُرفع إلى Git.
- ملفات الوسوم المجمّعة والتقارير فقط تُستخدم لتحديث جدول الأرقام في `docs/visual_search.md`.
