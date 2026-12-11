// R171 AI 助手壳：右下浮钮 → 右侧抽屉（桌面 420px / 手机全屏）。
// 消息区为同源 iframe（ai-frame.html）：官方 pi-web-ui <agent-interface> 与其
// Tailwind 样式在 iframe 文档内，与宿主页完全隔离；同源 fetch 自动携带会话 cookie。
// 会话在浏览器端 pi Agent 内存中；「新会话」= iframe reload。
(function () {
  if (!document.body || document.body.dataset.ai !== "1") return;

  var fab = document.createElement("button");
  fab.id = "ai-fab"; fab.type = "button"; fab.title = "AI 助手"; fab.textContent = "✦";
  fab.style.cssText = "position:fixed;right:18px;bottom:calc(18px + env(safe-area-inset-bottom,0px));z-index:70;" +
    "width:46px;height:46px;border-radius:50%;border:none;cursor:pointer;background:var(--acc,#c0392b);" +
    "color:#fff;font-size:20px;box-shadow:0 4px 16px rgba(0,0,0,.3)";
  document.body.appendChild(fab);

  var drawer = document.createElement("div");
  drawer.id = "ai-drawer";
  document.body.appendChild(drawer);

  var style = document.createElement("style");
  style.textContent =
    "#ai-drawer{position:fixed;top:0;right:-460px;width:min(440px,100vw);height:100vh;z-index:95;" +
    "background:var(--card,#fff);color:var(--txt,#222);box-shadow:-8px 0 30px rgba(0,0,0,.25);" +
    "display:flex;flex-direction:column;transition:right .25s ease}" +
    "#ai-drawer.open{right:0}" +
    "@media (max-width:719px){#ai-drawer{width:100vw;right:-100vw}#ai-drawer.open{right:0}}" +
    "#ai-drawer .ai-head{display:flex;align-items:center;gap:8px;padding:10px 14px;" +
    "border-bottom:1px solid var(--line,#ddd);flex:0 0 auto}" +
    "#ai-drawer .ai-head b{flex:1}" +
    "#ai-drawer .ai-head button{border:1px solid var(--line,#ddd);background:none;border-radius:8px;" +
    "padding:4px 10px;cursor:pointer;color:inherit;font:inherit}" +
    "#ai-drawer .ai-frame-wrap{flex:1;min-height:0}" +
    "#ai-drawer iframe{border:none;width:100%;height:100%;display:block}";
  document.head.appendChild(style);

  drawer.innerHTML =
    '<div class="ai-head"><b>✦ AI 助手</b>' +
    '<button type="button" data-act="new">新会话</button>' +
    '<button type="button" data-act="close">—</button></div>' +
    '<div class="ai-frame-wrap"></div>';

  var wrap = drawer.querySelector(".ai-frame-wrap");
  var frame = null;

  function ensureFrame() {
    if (frame) return;
    frame = document.createElement("iframe");
    frame.src = "/static/ai-frame.html?theme=" + encodeURIComponent(
      document.documentElement.dataset.theme || "light");
    frame.title = "AI 助手";
    wrap.appendChild(frame);
    // R171g：宿主主题切换 → 通知 iframe 同步暗色（ai-ui.css 的 .dark 变量组）
    var mo = new MutationObserver(function () {
      if (frame && frame.contentWindow) {
        frame.contentWindow.postMessage(
          { type: "ai-theme", value: document.documentElement.dataset.theme || "light" }, "*");
      }
    });
    mo.observe(document.documentElement, { attributes: true, attributeFilter: ["data-theme"] });
  }

  function open() {
    drawer.classList.add("open");
    fab.style.display = "none";
    ensureFrame();
  }
  function close() {
    drawer.classList.remove("open");
    fab.style.display = "";
  }
  fab.onclick = open;
  drawer.querySelector('[data-act="close"]').onclick = close;
  drawer.querySelector('[data-act="new"]').onclick = function () {
    if (frame) frame.src = "/static/ai-frame.html?t=" + Date.now();   // 重载即新会话
  };
})();
