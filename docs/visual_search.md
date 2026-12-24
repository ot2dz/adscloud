# البحث البصري في AdsCloud (`search_by_image`)

> هذا المستند يوثّق مخرجات **Task 0 (فحص بيئة الإنتاج وحسم مخزن المتجهات)** من الخطة `plans/001-visual-search-mvp.md`. سيُستكمل بقية المستند (النموذج، المعايرة، النشر، التراجع) في المهام اللاحقة بعد موافقة المستخدم على قرارات Task 0.

---

## البيئة (مخرجات Task 0 — تاريخ الفحص: 2026-12-24)

نُفّذت كل الاستعلامات على قاعدة الإنتاج بوضع القراءة فقط الإلزامي (`default_transaction_read_only = on`) دون أي `CREATE` أو `ALTER` أو `CREATE EXTENSION`، ودون قراءة `.env` أو طباعة `DATABASE_URL` أو أي سر.

### 1. قاعدة البيانات PostgreSQL وتوفّر `pgvector`

| البند | النتيجة المقيسة |
|---|---|
| نسخة PostgreSQL | `PostgreSQL 16.15 on x86_64-pc-linux-musl, compiled by gcc (Alpine 15.2.0) 15.2.0, 64-bit` |
| صورة الحاوية | `postgres:16-alpine` (حاوية `metaads-db` على Coolify) |
| حجم قاعدة البيانات (`postgres`) | `2,739 MB` |
| توفّر امتداد `vector` (`pg_available_extensions`) | **غير متوفر** (`0 rows`) |

### 2. موارد خادم Coolify

فُحصت الموارد مباشرة على خادم الإنتاج (`ot2dz` / Coolify `v4.7.13`):

| المورد | القيمة المقيسة | ملاحظات |
|---|---|---|
| المعالج (CPU) | **3 أنوية افتراضية (vCPUs)** — `AMD EPYC-Rome Processor` | متوسط الحمل وقت الفحص: `0.58 / 0.59 / 0.56` |
| الذاكرة (RAM) | **3.7 GiB إجمالية** (`1.7 GiB` مستخدمة، **`2.0 GiB` متاحة**) | Swap: `4.0 GiB` (`2.9 GiB` مستخدمة، `1.1 GiB` حرة) |
| القرص (`/` على `/dev/sda1`) | **75 GB إجمالي** (`27 GB` مستخدم، **`45 GB` حر** — `38%`) | مساحة مريحة جداً للمصغّرات والمتجهات |
| المعالج الرسومي (GPU) | **لا يوجد GPU للحوسبة** | محول عرض افتراضي فقط (`Red Hat Virtio 1.0 GPU`)، بلا NVIDIA/CUDA |

استهلاك الذاكرة الحي لحاويات مشروع `MetaAds` وقت الفحص:
- `metaads-db` (`postgres:16-alpine`): `557.8 MiB`
- `MetaAdsPlaywright-web`: `297.7 MiB`
- `fbscraper`: `116.6 MiB`
- `tablet-gateway`: `52.95 MiB`
- `adscloud-mcp`: `9.64 MiB`

> **تنبيه تشغيلي مهم (الذاكرة):** القرص الحر (`45 GB`) كافٍ جداً، لكن الذاكرة (`3.7 GiB` إجمالاً مع `2.0 GiB` متاحة و`2.9 GiB` swap قيد الاستخدام) هي القيد الفعلي. تشغيل `Qdrant` بالكامل داخل RAM إلى جانب `adscloud-embedder` (PyTorch CPU) سيتجاوز المتاح ما لم يُضبط Qdrant بوضع التخزين على القرص (`on_disk: true` / `mmap`) ويُختَر نموذج خفيف (أو ONNX Runtime في المهمة 2) مع حدود RAM صارمة؛ كما يُنصح بدراسة ترقية RAM الخادم إلى `8 GiB` عند نقل إطارات الفيديو إلى الإنتاج.

### 3. أعداد البنك والوسائط المميزة (السوق الجزائري `dz`)

النطاق: `market IS NULL OR market = 'dz'` (إجمالي كل الأسواق في الجدول: `267,979` إعلاناً؛ تاريخ أحدث إعلان وتجميع: `2026-12-24`).

| المؤشر | العدد | النسبة |
|---|---:|---:|
| إجمالي إعلانات `dz` | **258,788** | `100%` |
| إعلانات `dz` لها صورة (`preview_image_url`) | **258,371** | `99.84%` من `dz` |
| إعلانات `dz` لها فيديو (`video_url` أو `video_sd_url`) | **199,114** | `76.94%` من `dz` |
| ↳ فيديو + `preview_image_url` معاً | `199,091` | `99.99%` من إعلانات الفيديو |
| ↳ فيديو فقط بلا `preview_image_url` | `23` | `0.01%` |
| ↳ بلا صورة ولا فيديو | `394` | `0.15%` |
| الإعلانات **النشطة** (`is_active = 1`) | **95,642** | `36.96%` من `dz` |
| ↳ النشطة ولها `preview_image_url` | **95,595** | `99.95%` من النشط |
| ↳ النشطة ولها فيديو (`video_url` أو `video_sd_url`) | **75,932** | **`79.39%` من النشط** |
| ↳ النشطة فيديو فقط بلا `preview_image_url` | `10` | `0.01%` |
| الإعلانات **المتوقفة** (`COALESCE(is_active,0) <> 1`) | **163,146** | `63.04%` من `dz` |
| ↳ المتوقفة ولها `preview_image_url` | `162,776` | `99.77%` من المتوقف |

**الوسائط المميزة (محسوبة بدقة على كامل جدول `dz` بنفس منطق `lifecycle.creative_key`):**

| المفتاح | كل `dz` | النشط فقط | آخر 30 يوماً (`start_date`) |
|---|---:|---:|---:|
| صور مميزة (`i:<filename>` من `preview_image_url`) | **224,647** | **77,329** | `144,029` |
| صور مميزة لإعلانات متوقفة فقط (لا تظهر في أي إعلان نشط) | `147,318` | — | — |
| صور مميزة لإعلانات ثابتة فقط (بلا فيديو) | `52,966` | `16,376` | — |
| فيديوهات مميزة (`v:<filename>`) | **136,411** | **49,169** | `87,522` |
| عمود `meta_ads.creative_key` المخزّن (يفضّل الفيديو ثم الصورة؛ `395` فارغ) | `190,459` | `66,354` | — |
| مجموعات المنتجات المميزة (`product_key`) | `60,100` | `16,586` | — |

> ملاحظة: عدد `i:<filename>` النشط (`77,329`) أكبر من `creative_key` النشط (`66,354`) لأن الفيديو الواحد (`v:<file>`) قد يحصل على اسم ملف غلاف مختلف (`preview_image_url`) عند نسخه في إعلانات أخرى؛ وإزالة التكرار اللاحقة عبر `sha256` و`phash` ستقلّص هذا العدد عملياً أثناء الفهرسة.

### 4. فحص الروابط الحية (عيّنة 500 رابط صورة + 50 فيديو)

أُجري الفحص مباشرة من خادم الإنتاج `ot2dz` على عيّنة عشوائية (`ORDER BY random()`) عبر `HTTP GET` مع التحقق من التوقيع الثنائي للصورة (`JPEG / PNG / WEBP / GIF`):

| الفئة | حجم العيّنة | روابط حية صالحة | `HTTP 403` (منتهية) | `HTTP 200` غير صورة | متوسط الحجم الخام | الوسيط الخام |
|---|---:|---:|---:|---:|---:|---:|
| صور إعلانات **نشطة** | `250` | **`190` (`76.0%`)** | `56` (`22.4%`) | `4` (`1.6%`) | `296,895 B` (~290 KiB) | `158,847 B` (~155 KiB) |
| صور إعلانات **متوقفة** | `250` | **`10` (`4.0%`)** | `239` (`95.6%`) | `1` (`0.4%`) | `606,533 B` (~592 KiB) | `184,806 B` (~180 KiB) |
| فيديوهات إعلانات **نشطة** (`HEAD`) | `50` | **`37` (`74.0%`)** | `13` (`26.0%`) | `0` | `1.60 MB` | `1.28 MB` |

**الخلاصة:** `95.6%` من روابط الإعلانات المتوقفة منتهية الصلاحية (`403`)، مقابل `76.0%` حية في النشط (والـ`22.4%` المتبقية في النشط تنتظر دورة تجديد الروابط اليومية أو توقفت حديثاً). هذا يؤكد ضرورة البدء بالنشط أولاً، وتخطي الوسائط المتوقفة الفاشلة بـ`expired_link` فوراً دون إعادة محاولة، وحفظ المصغّرات محلياً عند الجمع.

### 5. تحليل الفيديو ومقترح إطارات الفيديو (Step 3b)

| الشريحة | الإجمالي | لها فيديو | نسبة الفيديو |
|---|---:|---:|---:|
| الإعلانات **النشطة** (`dz`) | `95,642` | `75,932` | **`79.39%`** |
| إعلانات آخر 30 يوماً (`start_date >= 2026-11-24`) | `163,251` | `124,990` | **`76.56%`** |
| إعلانات آخر 30 يوماً (`collected_at >= 2026-11-24`) | `198,123` | `152,356` | **`76.90%`** |

بما أن نسبة الفيديو في النشط (**`79.39%`**) تتجاوز عتبة **`40%`** بنحو الضعف، **يُقترح على المستخدم النظر في نقل «إطارات الفيديو» من الخطة 002 إلى MVP** (أو إطلاقها كمرحلة `1b` فورية مباشرة بعد استقرار صور الغلاف).

**تقدير كلفة نقل إطارات الفيديو إلى MVP (على افتراض 3 إطارات إضافية لكل فيديو مميز بجانب `preview_image_url`):**
- **النطاق:** `49,169` فيديو نشط مميز (المتوقع حياً حالياً بنحو `74%` ≈ `36,385` فيديو) → **`+109,155`** إطاراً حياً حالياً (أو **`+147,507`** إطاراً لكل النشط).
- **الاعتماديات وحجم الحاوية:** إضافة `ffmpeg` إلى `Dockerfile.embed` (`+80 إلى +120 MB` على حجم الصورة).
- **نقل البيانات (bandwidth) للـbackfill الأولي:** `36,385 × 1.60 MB ≈ 56.9 GiB` للحي الآن (وحتى `76.8 GiB` لكل النشط)، باستخدام `video_sd_url` أولاً لتخفيف الحجم.
- **القرص الإضافي:**
  - مصغّرات (بالمتوسط المقيس `18,429 B`): **`+1.87 GiB`** للحي الآن (`+2.53 GiB` لكل النشط) خاماً، أو ~`+2.08 إلى +2.81 GiB` على `ext4`.
  - متجهات + فهرس HNSW (`≈ ×3` حجم المتجهات الخام): **`+480 MiB`** عند `384d` (`+648 MiB` لكل النشط)، أو **`+959 MiB`** عند `768d` (`+1.27 GiB` لكل النشط).
- **الزمن الإضافي للـbackfill على `3 vCPUs` (مع تقييد المفهرس بنصف الأنوية):** بتقدير أولي `0.8–1.5` ثانية/فيديو (تحميل SD + استخراج 3 إطارات رئيسية عبر `ffmpeg` + تضمين 3 صور على CPU)، يحتاج backfill الفيديوهات النشطة الحية قرابة **`8–15` ساعة** (وحتى `11–20` ساعة لكل النشط؛ يُدقّق الرقم بعد قياس ms/صورة في المهمة 2).
- **التوصية التنفيذية للقرار:**
  - **الخيار (أ) — مرحلي سريع (مفضّل مع `3.7 GiB` RAM الحالية):** إبقاء MVP1a على `preview_image_url` (التي تغطي `99.95%` من النشط بما فيها أغلفة الفيديو) للوصول لبحث حي سريع وقياس استهلاك RAM الفعلي، ثم إضافة استخراج `3` إطارات/فيديو فوراً في خطوة تالية مباشرة.
  - **الخيار (ب) — إدراج إطارات الفيديو داخل MVP الآن:** إضافة `ffmpeg` واستخراج `3` إطارات لكل فيديو نشط مميز في المهمة 5، بشرط اعتماد `on_disk: true` في Qdrant ونموذج خفيف (`384d`) ومراقبة RAM/swap عن قرب (أو ترقية RAM الخادم).

### 6. تقدير قرص المصغّرات والمتجهات وفهرس HNSW (Step 3c)

**قياس حقيقي على 200 صورة حية مميزة** من إعلانات `dz` النشطة (`MEASURED_N = 200`, `unique_sha = 200`، التوزيع: `185 JPEG`، `14 PNG`، `1 WEBP`، متوسط الأبعاد `982 × 1538 px`):
- مصغّرة `384px` أطول ضلع (`JPEG quality=80` قياسي):
  - **المتوسط:** **`18,429` بايت (`18.00 KiB`)**
  - **الوسيط:** `16,741` بايت (`16.35 KiB`)
  - **`p90`:** `28,880` بايت (`28.20 KiB`)
  - **الأدنى / الأقصى:** `1,989 B` / `55,232 B`
- مع `optimize=True`: المتوسط **`17,898` بايت (`17.48 KiB`)**، الوسيط `16,283` بايت (توفير `2.9%`).

**التقدير الكلي للقرص** (بمتوسط `18,429 B` للمصغرة، مع عمود إضافي لهامش كتل `ext4` بنحو `+2 KiB/ملف`؛ وحجم المتجهات = `N × dim × 4 B` خام + فهرس HNSW تقريباً `×2` أي إجمالي `×3` الخام):

| السيناريو | عدد الوسائط `N` | قرص المصغّرات (خام / `ext4`) | متجهات + HNSW (`384d`) | متجهات + HNSW (`512d`) | متجهات + HNSW (`768d`) | الإجمالي التقريبي (`384d` / `768d`) |
|---|---:|---:|---:|---:|---:|---:|
| النشط صور فقط (الحي حالياً ~76%) | `58,770` | `1.01 GiB` / `1.12 GiB` | `86 + 172 = 258 MiB` | `115 + 230 = 344 MiB` | `172 + 344 = 517 MiB` | **`1.37 GiB`** / **`1.63 GiB`** |
| النشط صور فقط (كل النشط المميز) | `77,329` | `1.33 GiB` / `1.47 GiB` | `113 + 227 = 340 MiB` | `151 + 302 = 453 MiB` | `227 + 453 = 680 MiB` | **`1.81 GiB`** / **`2.14 GiB`** |
| كل `dz` صور فقط (الحي المقدّر حالياً) | `64,663` | `1.11 GiB` / `1.23 GiB` | `95 + 189 = 284 MiB` | `126 + 253 = 379 MiB` | `189 + 379 = 568 MiB` | **`1.51 GiB`** / **`1.79 GiB`** |
| كل `dz` صور فقط (سقف نظري كامل) | `224,647` | `3.86 GiB` / `4.28 GiB` | `329 + 658 = 987 MiB` | `439 + 878 = 1.29 GiB` | `658 + 1,316 = 1.93 GiB` | **`5.25 GiB`** / **`6.21 GiB`** |
| النشط + 3 إطارات/فيديو (الحي حالياً) | `167,925` | `2.88 GiB` / `3.20 GiB` | `246 + 492 = 738 MiB` | `328 + 656 = 984 MiB` | `492 + 984 = 1.44 GiB` | **`3.92 GiB`** / **`4.64 GiB`** |
| النشط + 3 إطارات/فيديو (كل النشط) | `224,836` | `3.86 GiB` / `4.29 GiB` | `329 + 659 = 988 MiB` | `439 + 878 = 1.29 GiB` | `659 + 1,317 = 1.93 GiB` | **`5.25 GiB`** / **`6.22 GiB`** |
| كل `dz` + 3 إطارات/فيديو (سقف نظري) | `633,880` | `10.88 GiB` / `12.09 GiB` | `929 + 1,857 = 2.72 GiB` | `1.21 + 2.42 = 3.63 GiB` | `1.81 + 3.63 = 5.44 GiB` | **`14.81 GiB`** / **`17.53 GiB`** |

كل السيناريوهات تقع بسهولة داخل القرص الحر (`45 GB`).

### 7. مقترح تقديم `thumbnail_url` بشكل محمي (Step 3d — مقترح فقط بلا تنفيذ)

بما أن روابط Meta CDN (`preview_image_url`) تنتهي خلال أيام (`22.4%` في النشط و`95.6%` في المتوقف)، أمامنا خياران لتقديم المصغّرات المحفوظة في نتائج `search_by_image` (ولن يُنفّذ أي مسار جديد إلا بعد موافقة المستخدم):

1. **الخيار (أ) — رابط موقّع قصير الصلاحية عبر `adscloud-mcp` (المقترح الافتراضي):**
   - المسار: `GET /visual/thumb/<media_id>?exp=<unix>&sig=<hmac_sha256>`
   - التوقيع: `HMAC-SHA256` على `f"{media_id}:{exp}"` بمفتاح بيئة جديد `VISUAL_THUMB_SIGNING_KEY` (≥ 32 حرفاً)، والمقارنة بـ`hmac.compare_digest`، وصلاحية قصيرة (مثلاً `3600` ثانية = ساعة واحدة).
   - الأمان والعزل: يقبل `media_id` عدداً صحيحاً موجباً فقط (لا مسارات ملفات إطلاقاً → منع تام لـPath Traversal)، ويعيد `Content-Type: image/jpeg` مع `X-Content-Type-Options: nosniff` و`Cache-Control: private, max-age=3600`، ولا يُسرّب `MCP_TOKEN` في الرابط.
   - مصدر الملف: تمرير داخلي من `adscloud-embedder` عبر الشبكة الداخلية لـCoolify بـ`EMBED_SERVICE_TOKEN` (لتفادي مشاركة volume الكتابة مع MCP)، أو ربط volume المصغّرات بوضع `:ro` (للقراءة فقط) في `adscloud-mcp`.
2. **الخيار (ب) — عدم تقديم `thumbnail_url` في MVP:**
   - إرجاع `thumbnail_url: null` والاكتفاء بـ`media_url` (رابط Meta CDN)، مع حفظ المصغّرات داخلياً لإعادة الفهرسة فقط. الميزة: صفر مسارات HTTP جديدة وصفر سطح هجوم إضافي؛ العيب: عدم عرض صورة المصغّرة للروابط المنتهية داخل عملاء MCP حتى تفعيل الخيار (أ).

### 8. القرار المقترح لـ`VISUAL_STORE` (Step 5)

- **القرار المقترح:** **`VISUAL_STORE=qdrant`** (حاوية Qdrant مستقلة داخلية على Coolify مع volume دائم، ودون المساس بصورة `postgres:16-alpine` أو قاعدة الإنتاج).
- **السبب (وفق قاعدة Step 5):** امتداد `vector` غير متوفر في `metaads-db` (`postgres:16-alpine`)، ولا يُعدَّل Postgres الإنتاج دون موافقة صريحة.
- **ضبط موصى به بسبب الـRAM (`3.7 GiB`):** تهيئة مجموعات Qdrant بـ`on_disk: true` للمتجهات وفهرس HNSW (`mmap`) للاستفادة من قرص SSD الحر (`45 GB`) وإبقاء استهلاك Qdrant للذاكرة في حدود منخفضة (`~100–250 MiB` بدلاً من تحميل الفهرس كاملاً في RAM).
- *(ملاحظة بديلة للمستخدم فقط، لا تُنفّذ تلقائياً):* إن رغب المستخدم بتجنّب تشغيل حاوية قاعدة بيانات إضافية توفيراً للذاكرة على الخادم الحالي، فالبديل الآخر يتطلب قراراً صريحاً منه إما بترقية RAM الخادم أو بالانتقال المخطط لصورة `pgvector/pgvector:pg16` بعد نسخة احتياطية كاملة.

---

### ملحق: الاستعلامات المستعملة (قراءة فقط، بلا أسرار)

كلها نُفذت مع `PGOPTIONS="-c default_transaction_read_only=on"`:

```sql
SHOW default_transaction_read_only;
SELECT version();
SELECT name, default_version, installed_version
FROM pg_available_extensions WHERE name = 'vector';
SELECT datname, pg_size_pretty(pg_database_size(datname)) AS size
FROM pg_database WHERE NOT datistemplate;
```

```sql
-- أعداد dz والنشط والفيديو وآخر 30 يوماً
WITH dz AS (
  SELECT is_active, start_date, collected_at,
    (COALESCE(TRIM(preview_image_url),'') <> '') AS has_img,
    (COALESCE(TRIM(video_url),'') <> '' OR COALESCE(TRIM(video_sd_url),'') <> '') AS has_vid
  FROM meta_ads WHERE market IS NULL OR market = 'dz'
)
SELECT COUNT(*) AS dz_total,
       COUNT(*) FILTER (WHERE has_img) AS dz_has_img,
       COUNT(*) FILTER (WHERE has_vid) AS dz_has_vid,
       COUNT(*) FILTER (WHERE is_active = 1) AS dz_active,
       COUNT(*) FILTER (WHERE is_active = 1 AND has_vid) AS dz_active_vid,
       COUNT(*) FILTER (WHERE start_date >= to_char(CURRENT_DATE - 30, 'YYYY-MM-DD')) AS dz_30d_start_total,
       COUNT(*) FILTER (WHERE start_date >= to_char(CURRENT_DATE - 30, 'YYYY-MM-DD') AND has_vid) AS dz_30d_start_vid,
       COUNT(*) FILTER (WHERE LEFT(collected_at,10) >= to_char(CURRENT_DATE - 30, 'YYYY-MM-DD')) AS dz_30d_coll_total,
       COUNT(*) FILTER (WHERE LEFT(collected_at,10) >= to_char(CURRENT_DATE - 30, 'YYYY-MM-DD') AND has_vid) AS dz_30d_coll_vid
FROM dz;
```

```sql
-- الوسائط المميزة (بمنطق lifecycle.creative_key)
WITH dz AS (
  SELECT is_active, start_date, product_key, creative_key,
    CASE WHEN COALESCE(TRIM(preview_image_url),'') <> ''
         THEN 'i:' || regexp_replace(split_part(TRIM(preview_image_url), '?', 1), '^.*/', '')
         ELSE NULL END AS img_key,
    CASE WHEN COALESCE(TRIM(video_url),'') <> ''
         THEN 'v:' || regexp_replace(split_part(TRIM(video_url), '?', 1), '^.*/', '')
         WHEN COALESCE(TRIM(video_sd_url),'') <> ''
         THEN 'v:' || regexp_replace(split_part(TRIM(video_sd_url), '?', 1), '^.*/', '')
         ELSE NULL END AS vid_key
  FROM meta_ads WHERE market IS NULL OR market = 'dz'
)
SELECT COUNT(DISTINCT img_key) AS distinct_img_key_all,
       COUNT(DISTINCT img_key) FILTER (WHERE is_active = 1) AS distinct_img_key_active,
       COUNT(DISTINCT vid_key) AS distinct_vid_key_all,
       COUNT(DISTINCT vid_key) FILTER (WHERE is_active = 1) AS distinct_vid_key_active,
       COUNT(DISTINCT NULLIF(TRIM(creative_key),'')) AS distinct_creative_key_col_all,
       COUNT(DISTINCT NULLIF(TRIM(creative_key),'')) FILTER (WHERE is_active = 1) AS distinct_creative_key_col_active
FROM dz;
```

```sql
-- عيّنة فحص الروابط الحية (250 نشط، 250 متوقف، و50 فيديو نشط)
SELECT ad_id, TRIM(preview_image_url) FROM meta_ads
WHERE (market IS NULL OR market='dz') AND is_active=1
  AND COALESCE(TRIM(preview_image_url),'')<>'' ORDER BY random() LIMIT 250;

SELECT ad_id, TRIM(preview_image_url) FROM meta_ads
WHERE (market IS NULL OR market='dz') AND COALESCE(is_active,0)<>1
  AND COALESCE(TRIM(preview_image_url),'')<>'' ORDER BY random() LIMIT 250;

SELECT ad_id, COALESCE(NULLIF(TRIM(video_sd_url),''), NULLIF(TRIM(video_url),'')) FROM meta_ads
WHERE (market IS NULL OR market='dz') AND is_active=1
  AND (COALESCE(TRIM(video_sd_url),'')<>'' OR COALESCE(TRIM(video_url),'')<>'')
ORDER BY random() LIMIT 50;
```
