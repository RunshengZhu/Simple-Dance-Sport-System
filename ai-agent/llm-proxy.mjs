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
  try {
    const events = streamSimple(model, context, {
      apiKey: API_KEY,
      temperature: opts.temperature,
      maxTokens: opts.maxTokens,
      reasoning: opts.reasoning,
      sessionId: opts.sessionId,
      maxRetryDelayMs: opts.maxRetryDelayMs,
    });
    for await (const ev of events) {
      const stripped = stripEvent(ev);
      if (stripped) res.write("data: " + JSON.stringify(stripped) + "\n");
      if (ev.type === "done" || ev.type === "error") break;
    }
    res.end();
  } catch (e) {
    try {
      res.write("data: " + JSON.stringify({
        type: "error", reason: "error", errorMessage: String(e && e.message || e).slice(0, 300),
      }) + "\n");
      res.end();
    } catch { /* 客户端已断开 */ }
  }
});

server.listen(PORT, "127.0.0.1", () => {
  console.log("[llm-proxy] listening on 127.0.0.1:" + PORT);
});
