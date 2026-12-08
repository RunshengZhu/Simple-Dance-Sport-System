#!/usr/bin/env node
// AI 助手 sidecar：pi agent 基础生命周期提供方（v4 方案）。
// 职责：会话（pi SessionManager.inMemory）/ agent 循环（tool_calls 回填到 finish）/
//       LLM 调用（bigmodel，OpenAI 兼容，models.json 由 FastAPI 生成）/ 流式事件外发。
// 不含业务：所有数据工具经 HTTP 回调 FastAPI /api/ai/tool 执行（钳制/审计/回读在 Python 侧）。
//
// 每问两次约束性 run（pi 已验证能力，无中途换工具依赖）：
//   phase A（router run）：仅 select_playbook 可见 → 模型选剧本 → 回调 FastAPI 激活
//   phase B（worker run）：setActiveToolsByName 收窄到剧本技能的工具面 → 续跑完成回答
// 闲聊：phase A 直接产出答案，无 phase B。

import http from "node:http";
import fs from "node:fs";
import path from "node:path";
import { createAgentSession, ModelRegistry, AuthStorage, SessionManager } from "@earendil-works/pi-coding-agent";
import { Type } from "typebox";

const PORT = parseInt(process.env.DSPORT_AI_SIDECAR_PORT || "8322", 10);
const TOKEN = process.env.DSPORT_AI_SIDECAR_TOKEN || "";
const AGENT_DIR = process.env.DSPORT_AI_AGENT_DIR || path.join(process.cwd(), "config");
const CATALOG_PATH = process.env.DSPORT_AI_TOOL_CATALOG || path.join(process.cwd(), "tool-catalog.json");
const CALLBACK_BASE = process.env.DSPORT_AI_CALLBACK_BASE || "http://127.0.0.1:8321";
const MAX_SWITCHES = 2;   // 一问内剧本切换上限（防失控）

const TOOL_CATALOG = JSON.parse(fs.readFileSync(CATALOG_PATH, "utf8")); // [{name,label,description,schema,guideline}]
const TOOL_BY_NAME = new Map(TOOL_CATALOG.map((t) => [t.name, t]));
const ALL_TOOL_NAMES = TOOL_CATALOG.map((t) => t.name);

function jsonSchemaToTypeBox(schema) {
  // pi 以 JSON Schema 校验工具参数（@earendil-works/pi-schema），TSchema 即 JSON Schema，
  // 这里按 schema.properties 翻译为 TypeBox（保持 description 供模型阅读）。
  const props = {};
  for (const [k, v] of Object.entries(schema.properties || {})) {
    let t;
    if (v.type === "integer") t = Type.Integer({ description: v.description || "" });
    else if (v.type === "number") t = Type.Number({ description: v.description || "" });
    else if (v.type === "boolean") t = Type.Boolean({ description: v.description || "" });
    else if (v.type === "array") t = Type.Array(Type.Unsafe(v.items || {}), { description: v.description || "" });
    else t = Type.String({ description: v.description || "" });
    props[k] = t;
  }
  return Type.Object(props);
}

const sessions = new Map(); // session_id -> { session, callbacks: Map<toolName, fn> }

async function createSession({ session_id, system, initial_active }) {
  const authStorage = AuthStorage.create(path.join(AGENT_DIR, "auth.json"));
  const modelRegistry = ModelRegistry.create(authStorage, path.join(AGENT_DIR, "models.json"));
  const model = modelRegistry.find("bigmodel", process.env.DSPORT_AI_MODEL || "glm-4.7-flashx");
  if (!model) throw new Error("model 未注册: " + (modelRegistry.getError() || "见 models.json"));

  const callbacks = new Map();
  const customTools = TOOL_CATALOG.map((t) => {
    const declared = new Set(Object.keys(t.schema.properties || {}));
    return {
      name: t.name,
      label: t.label,
      description: t.description,
      parameters: jsonSchemaToTypeBox(t.schema),
      promptSnippet: t.guideline ? undefined : undefined,
      promptGuidelines: t.guideline ? [t.guideline] : undefined,
      prepareArguments: (args) => {
        // pstack/pi 双保险：模型幻觉出的未声明参数直接剥掉
        const out = {};
        for (const k of Object.keys(args || {})) if (declared.has(k)) out[k] = args[k];
        return out;
      },
      async execute(_id, params) {
        // 全部工具回调 FastAPI 执行（comp_id 由服务端钳制注入，模型传参被忽略）
        const r = await fetch(CALLBACK_BASE + "/api/ai/tool", {
          method: "POST",
          headers: { "Content-Type": "application/json", "X-Sidecar-Token": TOKEN },
          body: JSON.stringify({ session_id, tool: t.name, args: params }),
        });
        const j = await r.json();
        if (j.activate && j.activate.length) applyActive(session_id, j.activate);
        if (j.guide) setSessionGuide(session_id, j.guide);
        if (j.ok === false && j.error)
          return { content: [{ type: "text", text: "错误[" + j.error.code + "]：" + j.error.message }], details: {} };
        return { content: [{ type: "text", text: JSON.stringify(j.data ?? j) }], details: {} };
      },
    };
  });

  const { session } = await createAgentSession({
    agentDir: AGENT_DIR,
    authStorage,
    modelRegistry,
    model,
    thinkingLevel: "off",
    noTools: "builtin",                       // 关闭编码类内置工具
    allowedToolNames: ALL_TOOL_NAMES,          // 硬门禁：只暴露业务工具
    customTools,
    initialActiveToolNames: initial_active || ["select_playbook"],
    sessionManager: SessionManager.inMemory(),
  });
  // 双保险：显式收窄（防护 initial 参数被默认设置覆盖）
  session.setActiveToolsByName(initial_active || ["select_playbook"]);
  // SYSTEM.md（agentDir）提供基线人设；此处再叠加会话级系统上下文（当前赛事快照）
  if (system) await session.prompt("【系统上下文】" + system);
  const entry = { session, callbacks, guide: "" };
  sessions.set(session_id, entry);
  return entry;
}

function applyActive(session_id, names) {
  const e = sessions.get(session_id);
  if (e) e.session.setActiveToolsByName(names.filter((n) => ALL_TOOL_NAMES.includes(n)));
}
function setSessionGuide(session_id, guide) {
  const e = sessions.get(session_id);
  if (e) e.guide = String(guide || "").slice(0, 4000);
}

const server = http.createServer(async (req, res) => {
  if (req.headers["x-sidecar-token"] !== TOKEN) {
    res.writeHead(403, {"Content-Type": "application/json"});
    return res.end(JSON.stringify({ error: "forbidden" }));
  }
  let body = "";
  req.on("data", (c) => (body += c));
  req.on("end", async () => {
    const payload = body ? JSON.parse(body) : {};
    try {
      if (req.url === "/session/create" && req.method === "POST") {
        const { session } = await createSession(payload);
        return res.end(JSON.stringify({ ok: true, tools: session.getAllTools().map((t) => t.name) }));
      }
      if (req.url === "/session/reset" && req.method === "POST") {
        const e = sessions.get(payload.session_id);
        if (e) { e.session.dispose(); sessions.delete(payload.session_id); }
        return res.end(JSON.stringify({ ok: true }));
      }
      if (req.url === "/health") return res.end(JSON.stringify({ ok: true, sessions: sessions.size }));

      if (req.url === "/chat" && req.method === "POST") {
        const entry = sessions.get(payload.session_id);
        if (!entry) return res.end(JSON.stringify({ error: "no_session" }));
        res.writeHead(200, {"Content-Type": "application/x-ndjson", "Cache-Control": "no-cache"});
        const send = (obj) => res.write(JSON.stringify(obj) + "\n");

        let deltas = 0, finalText = "", switched = 0, answer = "";
        const onEnd = (e) => {
          if (e.message?.role === "assistant" && e.message.content)
            answer = e.message.content.filter((c) => c.type === "text").map((c) => c.text).join("");
        };
        const sub = entry.session.subscribe((e) => {
          if (e.type === "message_update" && e.assistantMessageEvent?.type === "text_delta") {
            deltas += 1;
            send({ type: "delta", text: e.assistantMessageEvent.delta });
          } else if (e.type === "message_end" && e.message?.role === "assistant") {
            const names = (e.message.toolCalls || []).map((t) => t.name);
            if (names.length) send({ type: "tool", names });
            if (e.message.content) {
              const t = e.message.content.filter((c) => c.type === "text").map((c) => c.text).join("");
              if (t) finalText = t;
            }
          }
          onEnd(e);
        });
        try {
          await entry.session.prompt(payload.message);
          // phase A 完成且选了剧本（guide 被回调注入）→ phase B 携带剧本要点续跑
          while (entry.guide && switched < MAX_SWITCHES) {
            const g = entry.guide;
            entry.guide = "";
            switched += 1;
            send({ type: "phase", n: switched });
            finalText = ""; answer = "";
            await entry.session.prompt(
              "已选择剧本并激活对应数据工具。剧本要点：\n" + g +
              "\n请据此继续完成上面的用户请求；查不到的信息显式说明，不要编造。");
          }
        } catch (err) {
          send({ type: "done", text: finalText || "", degraded: true, error: String(err).slice(0, 200) });
          sub();
          return res.end();
        }
        sub();
        send({ type: "done", text: finalText || answer, degraded: false, deltas });
        return res.end();
      }
      res.writeHead(404); res.end(JSON.stringify({ error: "not_found" }));
    } catch (err) {
      if (!res.headersSent) res.writeHead(500, {"Content-Type": "application/json"});
      res.end(JSON.stringify({ error: String(err).slice(0, 300) }));
    }
  });
});

server.listen(PORT, "127.0.0.1", () => console.log("ai sidecar on 127.0.0.1:" + PORT));
