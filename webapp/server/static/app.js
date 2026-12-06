// 通用前端脚本：SSE 连接（断线降级为轻刷新，禁止裸整页重载）与软刷新工具

// 软刷新：保存滚动位置后重载，load 后恢复（按 URL 键控，10s 内有效）。
// 结构性事件（计算完成/发布/开闭场）确需重载时一律走这里，避免视口跳顶。
function softReload() {
  try { if (window.__beforeSoftReload) window.__beforeSoftReload(); } catch (e) {}   // R63：结构性重载前让页面同步保存未提交作答
  try {
    sessionStorage.setItem('__sr' + location.pathname + location.search,
      JSON.stringify({ y: window.scrollY || 0, t: Date.now() }));
  } catch (e) {}
  location.reload();
}
(function () {
  try {
    var k = '__sr' + location.pathname + location.search;
    var raw = sessionStorage.getItem(k);
    if (!raw) return;
    sessionStorage.removeItem(k);
    var d = JSON.parse(raw);
    if (Date.now() - d.t > 10000 || !d.y) return;
    /* R160：恢复必须瞬时——默认行为受全局 scroll-behavior:smooth 影响，
       检录/主持台等长列表页重载后会看到 1s+ 的滚动动画（像「点击后乱滚」） */
    setTimeout(function () { window.scrollTo({top: d.y, behavior: 'instant'}); }, 0);
    setTimeout(function () { window.scrollTo({top: d.y, behavior: 'instant'}); }, 150);
  } catch (e) {}
})();

/* R160：两级导航的当前页签滚入可视区——≤760px 下二级导航横滑，
   深处的步骤（⑤⑥）active 态会被裁在屏幕外 */
(function () {
  var a = document.querySelector('.nav-level2 .nav-sub-item.active');
  if (!a) return;
  var c = a.parentElement;
  if (c.scrollWidth <= c.clientWidth) return;
  c.scrollLeft = Math.max(0, a.offsetLeft - c.clientWidth / 2 + a.offsetWidth / 2);
})();

function connectSSE(streamUrl, handlers, pollFn, pollMs) {
  pollMs = pollMs || 5000;
  var pollTimer = null, alive = false, debTimer = null, dirty = null;
  var badge = document.getElementById('net-badge');
  function setAlive(a) { alive = a; if (badge) badge.className = 'badge' + (a ? '' : ' off'); }
  // 500ms 窗口内多个事件合并为最后一个（风暴下只刷一次）；页面隐藏时挂起，
  // 回到前台补一次，避免后台无谓重载/重绘。
  function fire(name, payload) {
    dirty = { name: name, payload: payload };
    if (document.hidden) return;
    if (debTimer) clearTimeout(debTimer);
    debTimer = setTimeout(function () {
      debTimer = null;
      var d = dirty; dirty = null;
      if (d && handlers && handlers[d.name]) handlers[d.name](d.payload);
    }, 500);
  }
  function startPoll() {
    setAlive(false);
    if (!pollFn || pollTimer) return;   // 幂等：EventSource 自动重连会反复触发 onerror，不能重置轮询节奏
    pollTimer = setInterval(function () {
      if (document.hidden) return;
      // 输入保护：用户正在填表/查询时跳过本轮刷新，避免打断输入
      var ae = document.activeElement;
      var typing = ae && (ae.tagName === 'INPUT' || ae.tagName === 'TEXTAREA' ||
                          ae.tagName === 'SELECT' || ae.isContentEditable);
      if (typing) return;
      pollFn();
    }, pollMs);
  }
  function stopPoll() { if (pollTimer) { clearInterval(pollTimer); pollTimer = null; } }
  document.addEventListener('visibilitychange', function () {
    if (!document.hidden && dirty && !debTimer) {
      var d = dirty; dirty = null;
      if (handlers && handlers[d.name]) handlers[d.name](d.payload);
    }
  });
  function connect() {
    try {
      var es = new EventSource(streamUrl);
      es.onopen = function () { setAlive(true); stopPoll(); };
      es.onerror = function () { setAlive(false); startPoll(); };
      Object.keys(handlers || {}).forEach(function (t) {
        es.addEventListener(t, function (e) {
          var payload = {};
          try { payload = JSON.parse(e.data).payload; } catch (err) {}
          fire(t, payload);
        });
      });
    } catch (e) { startPoll(); }
  }
  connect();
}

async function api(method, url, body) {
  var opt = { method: method, headers: {} };
  if (body !== undefined) { opt.headers['Content-Type'] = 'application/json'; opt.body = JSON.stringify(body); }
  var r = await fetch(url, opt);
  var data = null;
  try { data = await r.json(); } catch (e) {}
  if (!r.ok) { throw new Error((data && data.detail) || ('HTTP ' + r.status)); }
  return data;
}

/* ---- R79：按钮级操作反馈兜底——busy 态 + 成功/失败 toast（所有写操作统一走这里） ---- */
async function btnFlow(btn, fn, okMsg) {
  if (!btn) return fn();
  if (btn.dataset.busy) return;
  btn.dataset.busy = '1';
  var old = btn.textContent;
  btn.classList.add('loading');
  btn.textContent = '处理中…';
  try {
    var r = await fn();
    if (okMsg) toast(typeof okMsg === 'function' ? okMsg(r) : okMsg, 'ok');
    return r;
  } catch (e) {
    toast(e.message || String(e), 'err');
    throw e;
  } finally {
    delete btn.dataset.busy;
    btn.classList.remove('loading');
    btn.textContent = old;
  }
}
/* 复制文本到剪贴板 + toast（直达链接页等） */
function copyText(text, okMsg) {
  function done() { toast(okMsg || '已复制', 'ok'); }
  if (navigator.clipboard && navigator.clipboard.writeText) {
    navigator.clipboard.writeText(text).then(done, function () { fallback(); });
  } else fallback();
  function fallback() {
    var ta = document.createElement('textarea');
    ta.value = text; document.body.appendChild(ta); ta.select();
    try { document.execCommand('copy'); done(); } catch (e) { toast('复制失败，请手动复制', 'err'); }
    ta.remove();
  }
}

/* ---- R42：轻量 toast（替代高频 alert）与返回顶部 ---- */
var _toastSeen = {};
function toast(msg, type, ms) {
  var wrap = document.getElementById('toast-wrap');
  if (!wrap) return;
  /* R138 反馈防打架：同文案 3s 内去重；同时在屏上限 3 条（挤掉最旧） */
  var key = (type || '') + '|' + msg;
  var now = Date.now();
  if (_toastSeen[key] && now - _toastSeen[key] < 3000) return;
  _toastSeen[key] = now;
  while (wrap.children.length >= 3) wrap.removeChild(wrap.firstChild);
  var el = document.createElement('div');
  el.className = 'toast ' + (type || '');
  el.textContent = msg;
  wrap.appendChild(el);
  setTimeout(function () {
    el.classList.add('gone');
    setTimeout(function () { el.remove(); }, 320);
  }, ms || 2600);
}
(function () {
  function pop(el) {   // 状态变化小弹跳
    if (!el) return;
    el.classList.remove('pop');
    void el.offsetWidth;
    el.classList.add('pop');
  }
  window.popBadge = pop;
  document.addEventListener('DOMContentLoaded', function () {
    var fab = document.createElement('button');
    fab.id = 'back-top';
    fab.type = 'button';
    fab.setAttribute('aria-label', '返回顶部');
    fab.textContent = '↑';
    fab.onclick = function () { window.scrollTo({ top: 0, behavior: 'smooth' }); };
    document.body.appendChild(fab);
    window.addEventListener('scroll', function () {
      fab.classList.toggle('show', window.scrollY > window.innerHeight * 1.6);
    }, { passive: true });
  });
})();
