// R170 AI 助手侧边栏：管理页右下浮钮 → 右侧抽屉（桌面 380px / 手机全屏）。
// 依赖页面标记：body[data-ai="1"]（由模板 bodyclass 注入）；会话 id 存 localStorage（按赛事键控）。
(function () {
  if (!document.body || document.body.dataset.ai !== "1") return;
  var CID = window.CID || 0;
  var SS_KEY = "aiSidebar:" + CID;
  var SSE_KEY = "aiSession:" + CID;

  var css = document.createElement("style");
  css.textContent = [
    "#ai-fab{position:fixed;right:18px;bottom:calc(18px + env(safe-area-inset-bottom,0px));z-index:70;",
    "width:46px;height:46px;border-radius:50%;border:none;cursor:pointer;background:var(--acc,#c0392b);",
    "color:#fff;font-size:20px;box-shadow:0 4px 16px rgba(0,0,0,.3)}",
    ".judge-sheet #ai-fab{bottom:calc(132px + env(safe-area-inset-bottom,0px))}",
    "#ai-drawer{position:fixed;top:0;right:-420px;width:min(400px,100vw);height:100vh;z-index:95;",
    "background:var(--card,#fff);color:var(--txt,#222);box-shadow:-8px 0 30px rgba(0,0,0,.25);",
    "display:flex;flex-direction:column;transition:right .25s ease}",
    "#ai-drawer.open{right:0}",
    "@media (max-width:719px){#ai-drawer{width:100vw;right:-100vw}}",
    "#ai-drawer .ai-head{display:flex;align-items:center;gap:8px;padding:10px 14px;border-bottom:1px solid var(--line,#ddd);flex:0 0 auto}",
    "#ai-drawer .ai-head b{flex:1}",
    "#ai-drawer .ai-head button{border:1px solid var(--line,#ddd);background:none;border-radius:8px;padding:4px 10px;cursor:pointer;color:inherit}",
    "#ai-drawer .ai-log{flex:1;overflow-y:auto;padding:12px 14px;display:flex;flex-direction:column;gap:10px}",
    ".ai-msg{max-width:92%;padding:8px 12px;border-radius:12px;font-size:.92rem;line-height:1.55;white-space:pre-wrap;word-break:break-word}",
    ".ai-msg.user{align-self:flex-end;background:var(--acc,#c0392b);color:#fff}",
    ".ai-msg.ai{align-self:flex-start;background:var(--hover,#f1efe9);border:1px solid var(--line,#ddd)}",
    ".ai-msg.ai.degraded{border-color:#d99a2b}",
    ".ai-msg.tool{align-self:center;color:var(--muted,#888);font-size:.78rem;background:none}",
    "#ai-drawer .ai-input{display:flex;gap:6px;padding:10px 12px;border-top:1px solid var(--line,#ddd);flex:0 0 auto}",
    "#ai-drawer .ai-input textarea{flex:1;resize:none;min-height:44px;max-height:140px;font:inherit;padding:8px 10px;",
    "border:1px solid var(--line,#ddd);border-radius:10px;background:var(--card,#fff);color:var(--txt,#222)}",
    "#ai-drawer .ai-input button{border:none;border-radius:10px;padding:8px 14px;background:var(--acc,#c0392b);color:#fff;cursor:pointer}",
    "#ai-drawer .ai-input button:disabled{opacity:.55}"
  ].join("");
  document.head.appendChild(css);

  var fab = document.createElement("button");
  fab.id = "ai-fab"; fab.type = "button"; fab.title = "AI 助手"; fab.textContent = "✦";
  document.body.appendChild(fab);

  var drawer = document.createElement("div");
  drawer.id = "ai-drawer";
  drawer.innerHTML =
    '<div class="ai-head"><b>✦ AI 助手</b><button type="button" data-act="new">新会话</button>' +
    '<button type="button" data-act="close">—</button></div>' +
    '<div class="ai-log"><div class="ai-msg ai">我是赛事筹备助手：报名审核、设项、赛程、报名设置、筹备体检都可以直接问我。' +
    '修改类操作会先向你复述影响。数据结论均来自当前赛事实测。</div></div>' +
    '<div class="ai-input"><textarea placeholder="例如：现在有多少报名？有冲突吗？" rows="2"></textarea>' +
    '<button type="button" data-act="send">发送</button></div>';
  document.body.appendChild(drawer);

  var log = drawer.querySelector(".ai-log");
  var ta = drawer.querySelector("textarea");
  var sendBtn = drawer.querySelector('[data-act="send"]');
  var busy = false;
  var sessionId = null;
  try { sessionId = localStorage.getItem(SSE_KEY); } catch (e) {}

  function open() { drawer.classList.add("open"); fab.style.display = "none"; ta.focus(); }
  function close() { drawer.classList.remove("open"); fab.style.display = ""; }
  fab.onclick = open;
  drawer.querySelector('[data-act="close"]').onclick = close;
  drawer.querySelector('[data-act="new"]').onclick = function () {
    sessionId = null; try { localStorage.removeItem(SSE_KEY); } catch (e) {}
    log.innerHTML = '<div class="ai-msg ai">新会话已开始。</div>';
  };
  ta.addEventListener("keydown", function (e) {
    if (e.key === "Enter" && !e.shiftKey) { e.preventDefault(); send(); }
  });
  sendBtn.onclick = function () { send(); };

  function page() { return location.pathname.split("/").filter(Boolean).pop() || ""; }
  function addMsg(cls, text) {
    var d = document.createElement("div");
    d.className = "ai-msg " + cls;
    d.textContent = text;
    log.appendChild(d);
    log.scrollTop = log.scrollHeight;
    return d;
  }

  function send() {
    var text = ta.value.trim();
    if (!text || busy) return;
    busy = true; sendBtn.disabled = true;
    addMsg("user", text);
    ta.value = "";
    var aiEl = addMsg("ai", "思考中…");
    var payload = { message: text, session_id: sessionId, page: page() };
    fetch("/api/ai/chat", {
      method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload), credentials: "same-origin",
    }).then(function (r) {
      if (r.status === 503) throw new Error("AI 助手暂不可用（稍后再试）");
      if (r.status === 429) throw new Error("请求过于频繁，请稍后再试");
      if (!r.ok) return r.json().then(function (d) { throw new Error(d.detail || "HTTP " + r.status); });
      return r.body.getReader();
    }).then(function (reader) {
      var buf = "", finalText = "", degraded = false;
      function pump() {
        return reader.read().then(function (chunk) {
          if (chunk.done) {
            aiEl.textContent = finalText || "（无输出）";
            if (degraded) aiEl.classList.add("degraded");
            busy = false; sendBtn.disabled = false;
            if (sessionId) { try { localStorage.setItem(SSE_KEY, sessionId); } catch (e) {} }
            log.scrollTop = log.scrollHeight;
            return;
          }
          buf += new TextDecoder().decode(chunk.value, { stream: true });
          var lines = buf.split("\n"); buf = lines.pop();
          lines.forEach(function (line) {
            if (!line.startsWith("data: ")) return;
            var evt; try { evt = JSON.parse(line.slice(6)); } catch (e) { return; }
            if (evt.type === "delta") {
              finalText += evt.text || "";
              aiEl.textContent = finalText;
              log.scrollTop = log.scrollHeight;
            } else if (evt.type === "tool" && evt.names && evt.names.length) {
              addMsg("tool", "⚙ " + evt.names.join("、"));
            } else if (evt.type === "done") {
              if (evt.text && !finalText) finalText = evt.text;
              degraded = !!evt.degraded;
              sessionId = sessionId || null;
            }
          });
          return pump();
        });
      }
      return pump();
    }).catch(function (err) {
      aiEl.classList.add("degraded");
      aiEl.textContent = String(err.message || err);
      busy = false; sendBtn.disabled = false;
    });
  }
})();
