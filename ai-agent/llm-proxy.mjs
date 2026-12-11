// LLM 代理：浏览器端 pi Agent（streamProxy）→ 本端点 → bigmodel。
// 协议见 @mariozechner/pi-agent-core/dist/proxy.js：
//   POST /api/stream  body {model, context, options}  响应逐行 "data: {event}\n"
// 事件按 ProxyAssistantMessageEvent 剥离 partial/toolCall/message 字段（客户端重建）。
// 鉴权：仅接受环回请求 + X-Proxy-Token（FastAPI 反代持有），LLM key 不出服务端。
import http from "node:http";
import { streamSimple } from "@mariozechner/pi-ai";

const PORT = parseInt(process.env.DSPORT_AI_PROXY_PORT || "8322", 10);
const TOKEN = process.env.DSPORT_AI_PROXY_TOKEN || "";
const BASE_URL = process.env.DSPORT_AI_BASE || "https://open.bigmodel.cn/api/paas/v4";
const API_KEY = process.env.DSPORT_AI_KEY || "";
// 白名单：客户端只能选 id，其余字段（provider/api/baseUrl/compat）一律服务端固定
const MODEL_IDS = (process.env.DSPORT_AI_MODELS || "glm-4.7-flashx,glm-4.7-flash")
  .split(",").map((s) => s.trim()).filter(Boolean);
// 首选模型挂起/超时时按序切换的备选（避免免费档高峰期长挂起拖死会话）
const FALLBACK_IDS = (process.env.DSPORT_AI_FALLBACK || "glm-4.7-flash")
  .split(",").map((s) => s.trim()).filter(Boolean);
const STREAM_TIMEOUT_MS = parseInt(process.env.DSPORT_AI_STREAM_TIMEOUT_MS || "120000", 10);
const FIRST_BYTE_MS = parseInt(process.env.DSPORT_AI_FIRST_BYTE_MS || "45000", 10);

function modelById(id) {
  if (!MODEL_IDS.includes(id)) return null;
  return {
    id,
    name: id,
    api: "openai-completions",
    provider: "zai", // 复用 zai 兼容层：bigmodel 与 z.ai 同源
    baseUrl: BASE_URL,
    compat: { supportsDeveloperRole: false, thinkingFormat: "zai", zaiToolStream: true },
    reasoning: true,
    input: ["text"],
    contextWindow: 131072,
    maxTokens: 98304,
    cost: { input: 0, output: 0, cacheRead: 0, cacheWrite: 0 },
  };
}

// pi-ai AssistantMessageEvent → ProxyAssistantMessageEvent（剥 partial/content/toolCall）
function stripEvent(ev) {
  switch (ev.type) {
    case "start":
      return { type: "start" };
    case "text_start":
    case "thinking_start":
      return { type: ev.type, contentIndex: ev.contentIndex };
    case "text_delta":
    case "thinking_delta":
    case "toolcall_delta":
      return { type: ev.type, contentIndex: ev.contentIndex, delta: ev.delta };
    case "text_end":
    case "thinking_end":
      return { type: ev.type, contentIndex: ev.contentIndex };
    case "toolcall_start": {
      const block = ev.partial && ev.partial.content[ev.contentIndex];
      return {
        type: "toolcall_start", contentIndex: ev.contentIndex,
        id: block?.id || "", toolName: block?.name || "",
      };
    }
    case "toolcall_end":
      return { type: "toolcall_end", contentIndex: ev.contentIndex };
    case "done":
      return { type: "done", reason: ev.reason, usage: ev.message?.usage };
    case "error":
      return {
        type: "error", reason: ev.reason || "error",
        errorMessage: ev.error?.errorMessage || "unknown", usage: ev.error?.usage,
      };
    default:
      return null;
  }
}

function readBody(req) {
  return new Promise((resolve, reject) => {
    let buf = "";
    req.on("data", (c) => { buf += c; if (buf.length > 4 * 1024 * 1024) reject(new Error("body too large")); });
    req.on("end", () => { try { resolve(JSON.parse(buf || "{}")); } catch (e) { reject(e); } });
    req.on("error", reject);
  });
}

const server = http.createServer(async (req, res) => {
  if (req.method === "GET" && req.url === "/health") {
    res.writeHead(200, { "Content-Type": "application/json" });
    res.end(JSON.stringify({ ok: true, models: MODEL_IDS }));
    return;
  }
  if (req.method !== "POST" || req.url !== "/api/stream") {
    res.writeHead(404).end();
    return;
  }
  // 环回 + 共享 token（FastAPI 反代持有）
  const raddr = req.socket.remoteAddress || "";
  if (!raddr.endsWith("127.0.0.1") && !raddr.endsWith("::1")) {
    res.writeHead(403).end(JSON.stringify({ error: "loopback only" }));
    return;
  }
  if (TOKEN && req.headers["x-proxy-token"] !== TOKEN) {
    res.writeHead(401).end(JSON.stringify({ error: "bad token" }));
    return;
  }
  let body;
  try {
    body = await readBody(req);
  } catch {
    res.writeHead(400).end(JSON.stringify({ error: "bad json" }));
    return;
  }
  const wanted = body.model && body.model.id;
  const model = modelById(wanted);
  if (!model) {
    res.writeHead(400).end(JSON.stringify({ error: "model not allowed: " + wanted }));
    return;
  }
  const context = body.context || {};
  const opts = body.options || {};
  res.writeHead(200, {
    "Content-Type": "text/plain; charset=utf-8",
    "Cache-Control": "no-store",
    "X-Accel-Buffering": "no",
  });

  // 单次流式调用：成功返回事件迭代终态；失败抛错（供 fallback 切换判断）。
  // markWrite 在首个事件写出到客户端时调用（用于判断「已开始输出，不可换模型」）。
  // 两段超时：首字节 45s（拥塞快速失败）+ 整体 120s（长回复上限）。
  async function runOnce(mdl, markWrite) {
    const abort = new AbortController();
    const fail = (msg) => abort.abort(new Error(msg));
    let firstByteTimer = setTimeout(() => fail("首字节超时 " + (FIRST_BYTE_MS / 1000) + "s（模型服务拥塞）"), FIRST_BYTE_MS);
    let totalTimer = null;
    try {
      const events = streamSimple(mdl, context, {
        apiKey: API_KEY,
        signal: abort.signal,
        timeoutMs: STREAM_TIMEOUT_MS,
        temperature: opts.temperature,
        maxTokens: opts.maxTokens,
        reasoning: opts.reasoning,
        sessionId: opts.sessionId,
        maxRetryDelayMs: opts.maxRetryDelayMs,
      });
      let any = false;
      for await (const ev of events) {
        any = true;
        if (firstByteTimer) { clearTimeout(firstByteTimer); firstByteTimer = null; }
        if (!totalTimer) totalTimer = setTimeout(() => fail("整体超时 " + (STREAM_TIMEOUT_MS / 1000) + "s"), STREAM_TIMEOUT_MS);
        const stripped = stripEvent(ev);
        if (stripped) {
          res.write("data: " + JSON.stringify(stripped) + "\n");
          markWrite();
        }
        if (ev.type === "done") return true;          // 正常完成
        if (ev.type === "error") throw new Error(ev.error?.errorMessage || "provider stream error");
      }
      return any;                                     // 流意外收尾
    } finally {
      if (firstByteTimer) clearTimeout(firstByteTimer);
      if (totalTimer) clearTimeout(totalTimer);
    }
  }

  // 首选 + 备选依序尝试，每个模型最多 2 次（拥塞场景下间歇性成功很常见）；
  // 只要本轮没产出任何事件就换下一个模型/重试，一旦已向客户端写出事件则不再切换，直接报错收尾。
  const candidates = [model, ...FALLBACK_IDS.filter((f) => f !== model.id).map(modelById).filter(Boolean)];
  let wroteAny = false;
  let lastErrMsg = "";
  const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
  outer:
  for (let i = 0; i < candidates.length; i++) {
    const mdl = candidates[i];
    for (let attempt = 1; attempt <= 2; attempt++) {
      try {
        const ok = await runOnce(mdl, () => { wroteAny = true; });
        if (!ok && !wroteAny) throw new Error("empty stream");
        try { res.end(); } catch { /* ignore */ }
        return;
      } catch (e) {
        lastErrMsg = String(e && e.message || e).slice(0, 200);
        console.error("[llm-proxy] model", mdl.id, "attempt", attempt, "failed:", lastErrMsg);
        if (wroteAny) break outer;   // 已有部分输出：不切换，直接收尾报错
        if (attempt < 2) await sleep(2000);
      }
    }
  }
  try {
    res.write("data: " + JSON.stringify({ type: "error", reason: "error",
      errorMessage: ("模型调用失败: " + lastErrMsg).slice(0, 300) }) + "\n");
  } catch { /* 客户端已断开 */ }
  try { res.end(); } catch { /* ignore */ }
});

server.listen(PORT, "127.0.0.1", () => {
  console.log("[llm-proxy] listening on 127.0.0.1:" + PORT);
});
