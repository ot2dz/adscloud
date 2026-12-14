// Sample (made-up) products for the mockup.
const STORE_COLORS = ['#2c6e63', '#ee6b2d', '#2f6fde', '#8b4fc9', '#d6453d', '#1f9d55'];
const PRODUCTS = [
  {e:'🧹', t:'t1', name:'مكنسة بخار يدوية', cat:'منزل', v:'g', vt:'يسكايل الآن', days:47, ads:23, stores:5, price:'4,900 دج',
   why:'<b>5 متاجر</b> تبيعو، أقدم إعلان عمره <b>47 يوم</b> ومازال يخدم.', pts:'2,3,3,5,6,8,9,12,14,18', video:true},
  {e:'💆', t:'t4', name:'جهاز تدليك الرقبة', cat:'صحة', v:'g', vt:'رابح مستمر', days:92, ads:41, stores:8, price:'5,500 دج',
   why:'يباع منذ <b>3 أشهر</b> بدون توقف، والمتاجر تجدد الإعلانات كل أسبوع.', pts:'6,7,7,8,8,9,8,9,9,10', video:true},
  {e:'🍳', t:'t5', name:'مقلاة هوائية 6 لتر', cat:'مطبخ', v:'b', vt:'رجع بعد توقف', days:12, ads:9, stores:3, price:'12,500 دج',
   why:'توقف <b>شهرين</b> ثم رجع بقوة هذا الأسبوع — إشارة طلب موسمي.', pts:'8,6,3,1,0,0,1,4,7,9', video:false},
  {e:'🧴', t:'t3', name:'سيروم إزالة البقع', cat:'تجميل', v:'a', vt:'تحت التجربة', days:6, ads:4, stores:1, price:'2,900 دج',
   why:'متجر واحد بدأ يجربو منذ <b>6 أيام</b>. باكري باش نحكمو عليه.', pts:'0,1,1,2,2,3,4,4,4,4', video:true},
  {e:'🔦', t:'t2', name:'كشاف LED قابل للشحن', cat:'أدوات', v:'r', vt:'توقف — لا تدخل', days:0, ads:0, stores:4, price:'1,800 دج',
   why:'<b>4 متاجر</b> جربوه وحبسو كامل في أقل من 10 أيام.', pts:'5,7,6,4,3,2,1,0,0,0', video:false, color:'#d6453d'},
  {e:'👟', t:'t6', name:'حذاء طبي مريح', cat:'لباس', v:'g', vt:'يسكايل الآن', days:33, ads:18, stores:4, price:'6,900 دج',
   why:'عدد الإعلانات <b>تضاعف</b> في آخر أسبوعين عند 4 متاجر.', pts:'1,2,2,3,5,6,8,10,13,16', video:true},
  {e:'🧸', t:'t1', name:'لعبة تعليمية خشبية', cat:'أطفال', v:'b', vt:'رجع بعد توقف', days:8, ads:6, stores:2, price:'3,200 دج',
   why:'رجع قبل <b>الدخول المدرسي</b> كيما العام الفايت.', pts:'6,4,2,0,0,0,2,3,5,6', video:true},
  {e:'💡', t:'t5', name:'مصباح حساس للحركة', cat:'منزل', v:'a', vt:'تحت التجربة', days:9, ads:5, stores:2, price:'2,400 دج',
   why:'متجرين يجربوه، واحد زاد إعلانات أمس.', pts:'0,1,1,1,2,2,3,3,4,5', video:false},
];

function storeDots(n) {
  let s = '';
  for (let i = 0; i < Math.min(n, 4); i++) s += `<span style="background:${STORE_COLORS[i]}">${'ABCD'[i]}</span>`;
  return s;
}

function productCard(p) {
  const color = p.color || (p.v === 'g' ? '#1f9d55' : p.v === 'b' ? '#2f6fde' : p.v === 'a' ? '#d98a07' : '#ee6b2d');
  return `<a class="card" href="ad.html">
    <div class="thumb ${p.t}">${p.e}
      <span class="v ${p.v}">${p.vt}</span>
      ${p.days ? `<span class="days">${p.days} يوم</span>` : ''}
      ${p.video ? '<span class="play">▶</span>' : ''}
    </div>
    <div class="c-body">
      <div style="display:flex;justify-content:space-between;gap:8px;align-items:baseline">
        <span class="c-title">${p.name}</span><span style="color:var(--muted);font-size:12px">${p.cat}</span>
      </div>
      <div class="why">💡 ${p.why}</div>
      <svg class="spark" data-pts="${p.pts}" data-color="${color}"></svg>
      <div class="stats">
        <div><b>${p.ads}</b>إعلان نشط</div>
        <div><b>${p.price}</b>سعر البيع</div>
      </div>
      <div class="c-foot">
        <div class="stores">${storeDots(p.stores)}<small>${p.stores} متاجر</small></div>
        <button class="star" onclick="event.preventDefault();this.textContent=this.textContent==='☆'?'⭐':'☆'">☆</button>
      </div>
    </div>
  </a>`;
}
