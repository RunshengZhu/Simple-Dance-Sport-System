// AI 助手浏览器端入口：官方 pi-web-ui <agent-interface> + pi-agent-core Agent。
// LLM 流量走 streamProxy → POST /api/stream（FastAPI 反代持 key）；工具执行回调 /api/ai/tool
// （同源 cookie 鉴权，服务端钳制 comp_id / confirm 门 / 审计）。
// playbook 激活：select_playbook 工具返回 tool_names，本端重设 agent.state.tools。
import { Agent } from "@mariozechner/pi-agent-core";
import { streamProxy } from "@mariozechner/pi-agent-core/dist/proxy.js";
import { AgentInterface } from "@mariozechner/pi-web-ui/dist/components/AgentInterface.js";
import { AppStorage, setAppStorage } from "@mariozechner/pi-web-ui/dist/storage/app-storage.js";
// 触发内置工具渲染注册（DefaultRenderer 兜底）+ 拿到注册器
import { registerToolRenderer } from "@mariozechner/pi-web-ui/dist/tools/index.js";
import { html } from "lit";
import { setTranslations } from "@mariozechner/mini-lit";
// Messages.js 直接使用 <markdown-block>/<code-block> 但不负责注册（官方全量入口经 artifacts 链注册）；
// 深度 import 绕过了 index 入口，这里补 side-effect 注册
import "@mariozechner/mini-lit/dist/MarkdownBlock.js";
import "@mariozechner/mini-lit/dist/CodeBlock.js";
// app.css 由壳在 shadow DOM 内单独引入（build.mjs 拷贝为 /static/ai-ui.css）

// ---- AppStorage stub：代理模式下无本地 key/会话存储需求 ----
const stubStore = { get: async () => "proxied", set: async () => {}, delete: async () => {}, all: async () => ({}) };
setAppStorage(new AppStorage(stubStore, stubStore, stubStore, undefined, {
  get: async () => null, put: async () => {}, delete: async () => {}, getQuotaInfo: async () => ({ usage: 0, quota: 0 }),
  requestPersistence: async () => false,
}));

// ---- 界面中文 ----
setTranslations({
  zh: {
    "Type a message...": "输入消息，例如：现在有多少报名？",
    "Type your message...": "输入消息，例如：现在有多少报名？",
    "Thinking...": "思考中…",
    Thinking: "思考",
    You: "我",
    Assistant: "助手",
    Send: "发送",
    Cancel: "取消",
    Copy: "复制",
    "Copied!": "已复制",
    Stop: "停止",
    "No session available": "会话不可用",
  },
});
try { localStorage.setItem("language", "zh"); } catch { /* 隐私模式忽略 */ }

// ---- 工具卡片：默认折叠为单行摘要（✓/✗ + 工具名 + 关键结果），点击展开 Input/Output ----
// 用原生 <details> 折叠：浏览器自持展开状态，流式重渲染不打断。
function summarizeEnvelope(env) {
  if (!env) return "";
  if (env.ok === false) {
    const e = env.error || {};
    return e.message || e.code || "执行失败";
  }
  const d = env.data;
  if (d == null) return "完成";
  if (typeof d !== "object") return String(d);
  const keys = ["count", "created_n", "updated", "编入报名条目", "生成正式名单行",
                "competition_id", "total", "pending", "approved", "rejected", "cid"];
  const parts = [];
  for (const k of keys) {
    if (d[k] !== undefined && d[k] !== null && typeof d[k] !== "object") parts.push(k + "=" + d[k]);
  }
  if (parts.length) return parts.join(" · ");
  if (Array.isArray(d.items)) return "返回 " + d.items.length + " 条";
  return "完成";
}

function makeCollapsedRenderer(meta) {
  return {
    render(params, result, isStreaming) {
      let env = null;
      try {
        env = JSON.parse((result?.content || []).filter((c) => c.type === "text").map((c) => c.text).join("\n"));
      } catch { /* 流式中还没有完整输出 */ }
      const failed = (result && result.isError) || (env && env.ok === false);
      const busy = !result || isStreaming;
      const icon = busy ? "⏳" : (failed ? "✗" : "✓");
      const tone = busy ? "" : (failed ? "text-red-600" : "text-green-600");
      const summary = busy ? "执行中…" : summarizeEnvelope(env) || (failed ? "执行失败" : "完成");
      const inputJson = params ? JSON.stringify(params, null, 1) : "";
      const outputText = (result?.content || []).filter((c) => c.type === "text").map((c) => c.text).join("\n");
      return {
        isCustom: true,
        content: html`
          <details class="p-2 border border-border rounded-md bg-card text-card-foreground">
            <summary class="cursor-pointer select-none flex items-center gap-2 text-sm text-muted-foreground">
              <span class="${tone} font-medium">${icon}</span>
              <span class="font-medium">${meta.label || meta.name}</span>
              <span class="truncate">${summary}</span>
            </summary>
            <div class="mt-2 space-y-2 text-xs">
              ${inputJson ? html`<div>
                <div class="font-medium mb-1 text-muted-foreground">Input</div>
                <code-block class="block" .code=${inputJson} language="json"></code-block>
              </div>` : ""}
              ${outputText ? html`<div>
                <div class="font-medium mb-1 text-muted-foreground">Output</div>
                <code-block class="block" .code=${outputText} language="json"></code-block>
              </div>` : ""}
            </div>
          </details>`,
      };
    },
  };
}

function makeModel(id) {
  // 与服务端 llm-proxy 的 modelById 保持一致（服务端只信任 id，其余字段固定）
  return {
    id, name: id, api: "openai-completions", provider: "zai",
    baseUrl: "", compat: {}, reasoning: true, input: ["text"],
    contextWindow: 131072, maxTokens: 98304,
    cost: { input: 0, output: 0, cacheRead: 0, cacheWrite: 0 },
  };
}

async function toolExec(name, args) {
  // 返回服务端 dispatch 的完整信封 {ok, data|error, guide?, activate?, truncated?}。
  // ok:false 不抛异常——模型需要读到错误文本自行纠正（如剧本名写错时给出可选列表）。
  const res = await fetch("/api/ai/tool", {
    method: "POST",
    headers: { "Content-Type": "application/json", "X-Requested-With": "ai-assistant" },
    credentials: "same-origin",
    body: JSON.stringify({ name, args: args || {} }),
  });
  if (res.status === 401) throw new Error("登录态失效，请刷新页面");
  if (res.status === 429) throw new Error("操作过于频繁，请稍后再试");
  const body = await res.json().catch(() => ({}));
  if (res.status >= 500) throw new Error((body.detail || "HTTP " + res.status));
  return body;
}

async function boot() {
  const res = await fetch("/api/ai/bootstrap", { credentials: "same-origin" });
  if (res.status === 503) throw new Error("AI 助手未配置");
  if (res.status === 401) throw new Error("登录态失效，请刷新页面");
  if (!res.ok) throw new Error("AI 助手初始化失败（HTTP " + res.status + "）");
  return res.json();
}

// ---- 挂载：container 由壳提供；onState 供壳显示加载/错误 ----
async function mount(container, onState) {
  onState && onState("loading");
  let cfg;
  try {
    cfg = await boot();
  } catch (e) {
    onState && onState("error", e.message);
    return null;
  }
  const allTools = (cfg.tools || []).map(makeAgentTool);
  const byName = new Map(allTools.map((t) => [t.name, t]));
  // 折叠式工具卡片（摘要行默认收起）
  for (const raw of cfg.tools || []) {
    if (raw && raw.name) registerToolRenderer(raw.name, makeCollapsedRenderer(raw));
  }

  function makeAgentTool(t) {
    return {
      name: t.name,
      label: t.label || t.name,
      description: t.description || "",
      parameters: t.parameters || { type: "object", properties: {} },
      execute: async (_toolCallId, params) => {
        const env = await toolExec(t.name, params);
        // select_playbook：按信封里的 activate（工具名数组）重设可用工具（playbook 激活）
        if (t.name === "select_playbook" && env && Array.isArray(env.activate) && env.activate.length) {
          const activated = env.activate.map((n) => byName.get(n)).filter(Boolean);
          if (activated.length) agent.state.tools = activated;
        }
        return {
          content: [{ type: "text", text: JSON.stringify(env).slice(0, 12000) }],
          details: env,
        };
      },
    };
  }

  const initial = (cfg.initial_tools || []).map((n) => byName.get(n)).filter(Boolean);
  const agent = new Agent({
    initialState: {
      systemPrompt: cfg.system_prompt || "",
      model: makeModel(cfg.model),
      thinkingLevel: "off",
      tools: initial.length ? initial : allTools,
      messages: [],
    },
    // streamProxy：proxyUrl="" → fetch("/api/stream")，同源自动带 cookie
    streamFn: (model, context, options) =>
      streamProxy(model, context, { ...options, proxyUrl: "", authToken: "cookie" }),
  });

  // lit @property 按引用比较；pi-agent-core 对 messages 原地 push（引用不变），
  // AgentInterface/message-list 判定"无变化"而永不重渲染。每个事件后复制数组换引用，
  // 先于 AgentInterface 的订阅注册（订阅按注册顺序 await），保证模板 setter 收到新引用。
  agent.subscribe(async (ev) => {
    agent.state.messages = [...agent.state.messages];
    // pi-agent-core 在 agent_end 监听器全部 settle 之后的 finally（finishRun）里才置
    // isStreaming=false，此后不再有任何事件——发送按钮会卡在停止态。
    // 监听器内不能 await（会阻塞 finishRun 本身），用宏任务延迟到 finishRun 之后刷新。
    if (ev && ev.type === "agent_end") {
      setTimeout(() => {
        const ai = document.querySelector("agent-interface");
        if (ai && ai.requestUpdate) ai.requestUpdate();
      }, 60);
    }
  });

  const chat = new AgentInterface();
  chat.session = agent;
  chat.enableAttachments = false;
  chat.enableModelSelector = false;
  chat.enableThinkingSelector = false;
  chat.className = "ai-assistant-ui";
  container.appendChild(chat);
  onState && onState("ready");

  return {
    agent,
    reset() {
      agent.reset();
      agent.state.tools = initial.length ? initial : allTools;
      agent.state.systemPrompt = cfg.system_prompt || "";
    },
  };
}

window.AIAssistant = { mount };
