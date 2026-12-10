# AI 助手 MVP 实现方案 v4 · pi agent 为基础生命周期提供方 · router skill → playbook → skill → tool

> 状态：**评审稿 v4**（2026-12-07）。四层划分沿用 v3；本版三个定档变化：
> ① **pi agent（pi.dev SDK）作为基础生命周期提供方**——会话 / 循环 / LLM 调用 / 流式
>    由 pi 承担，以 Node sidecar 形态嵌入（生产机现无 Node → vendor 化运行时，见 §6）；
> ② **不做记忆等复杂机制**：会话保存在 sidecar 内存，窗口 = 最近 20 轮，重启即清；
> ③ **写工具进入 MVP**——目标是赛事筹备场景「准确感知、方便修改」：当前赛事全量信息可查，
>    设项 / 报名审核 / 赛程 / 报名设置可直接修改（钳制 + 复用服务端校验 + 审计 + 回读）。
> 模型实测依据：`glm-4.7-flashx` p50 0.51s、并行工具调用与多轮往返正确（2026-12-07）。

## 0. MVP 目标（一句话）

管理员在侧边栏说一句话 → 唯一的 **router skill** 选中正确的 **playbook** → playbook 激活相关
**skill** → skill 索引 **tool** → 准确读出当前赛事任意信息、并直接完成筹备数据修改。

## 1. 生命周期归属（谁提供什么）

| 生命周期环节 | 提供方 | 说明 |
| --- | --- | --- |
| 会话（创建 / 复用 / 窗口 / 清理） | **pi SDK** | sidecar 进程内存态；`session_id` 由 FastAPI 透传 |
| agent 循环（tool_calls 回填到 finish） | **pi SDK** | ≤max_steps；流式增量回调 |
| LLM 调用（bigmodel，OpenAI 兼容） | **pi SDK** provider 配置 | key/base/model 走 `.env` 同源变量 |
| 路由 / 剧本 / 技能 / 工具四层 | 本系统（`ai/` 数据 + FastAPI 执行器） | pi 只认「router skill + 动态工具面」 |
| 身份 / 权限 / 钳制 / 限流 / 审计 / 上下文快照 | FastAPI | 复用 require_admin、_audit、限流骨架 |
| 工具执行 | FastAPI `/api/ai/tool`（仅 127.0.0.1 回环） | sidecar 回调 → Python 执行 → JSON 返回 |

拓扑：

```
浏览器侧边栏 ─SSE─ FastAPI(8321: 鉴权/限流/审计/上下文快照)
                        │ localhost HTTP（内网回环，sidecar 令牌互证）
                        ▼
              ai-agent sidecar(8322, pi SDK)
                router skill（会话创建时装载，唯一常驻技能）
                ├─ select_playbook 工具 → 回调 FastAPI 装载剧本并激活 skills
                └─ 激活后的数据工具 → 回调 FastAPI /api/ai/tool 执行（钳制+审计+回读）
```

## 2. 唯一 router skill（会话启动时装载）

```markdown
---
name: router
description: 赛事筹备助手的总入口：判断意图，选择且仅选择一套 playbook
---
你是「冬季锦标赛」赛事筹备助手。当前赛事与管理员身份由系统注入，你只能操作当前赛事。

可用的剧本（用 select_playbook 选中后才能获得对应数据工具）：
- setup-projects   设项筹备：批量/单个创建与调整项目、参赛形式、舞种
- registration-review 报名审核：统计、冲突解释、通过与驳回
- schedule-plan    赛程编排：结构查看、场次增改、默认赛程生成
- registration-settings 报名设置：开放开关、限报、报名说明
- prep-status      筹备总览与体检：完成度、doctor 结论、缺口清单

规则：
1. 先判断意图属于哪个剧本，调用 select_playbook；一个问题只选一套，明确跨域时选两套先后处理
2. 闲聊/问候/系统外问题：不选剧本，直接回答并说明能力边界
3. 所有数据结论必须来自工具返回（标注「实测」），查不到显式说明
```

- **会话创建时装载，唯一常驻**；`select_playbook` 是会话初始唯一的工具。
- 切换剧本 = 再次调用 `select_playbook`（sidecar 重新激活），自然支持跨域追问。

## 3. Playbook（若干，按筹备场景）

| playbook | skills（激活清单） | 典型问题 |
| --- | --- | --- |
| `setup-projects` | project-mgmt | 「加三个新人组的恰恰/伦巴单项，全双人」「把 P07 改成集体」 |
| `registration-review` | registration | 「现在多少报名？哪些冲突？帮我说明每条的裁决依据」 |
| `schedule-plan` | schedule | 「P01 几轮几场？」「给 P05 按默认规则生成赛程」「把 E17 改到第二天」 |
| `registration-settings` | settings | 「开放报名，限每人 2 项，写上截止时间说明」 |
| `prep-status` | overview, doctor | 「筹备还差什么？」「体检有什么问题？」 |

剧本 md = YAML 头（`name/pages/skills/max_steps`）+ 职责与要点正文（同 v3，懒加载）。

## 4. Skill 与 Tool 清单（筹备场景全覆盖）

| skill | tools（W=写） | 说明 |
| --- | --- | --- |
| project-mgmt | `projects_list` · `project_create`(W) · `project_update`(W) · `project_delete`(W, 需 confirm) · `projects_batch_generate`(W) | 设项与批量生成；删除仅限无报名的项目 |
| registration | `reg_stats` · `registrations_list` · `conflicts_list` · `review_registrations`(W) | 审核动作复用既有 review API 校验，回读生效状态 |
| schedule | `schedule_structure` · `schedule_add`(W) · `schedule_update`(W) · `schedule_delete`(W, 需 confirm) · `schedule_generate`(W) | 仅未开赛场次可改；生成=按项目默认规则 |
| settings | `settings_get` · `settings_update`(W) | 报名开放 / reg_modes / 限报 / 说明 |
| overview | `comp_snapshot` · `doctor_summary` · `runboard_status` | 当前赛事全量感知 + 体检 |
| roster | `roster_lookup` | 背号/姓名/单位模糊查报项与搭档 |

- **写安全四件套**：① comp_id 取会话钳制值（模型传参忽略）；② 复用现有 API 的服务端校验
  （直接调同一批处理函数，非法即类型化错误）；③ 每次写 `_audit("AI助手", tool, 参数摘要, 结果)`；
  ④ **写后回读**：返回修改后的最新状态，模型据此向用户确认「已生效」。
- `confirm: true` 仅两个删除类工具需要（模型必须先向用户复述影响并获得同意）；禁入清单：
  退回评分 / 清空检录 / 备份恢复 / 文件删除 / 用户口令——MVP 不注册。

## 5. 当前赛事感知（「准确感知打开的当前赛事」）

- 会话创建时注入**上下文快照**（≤4KB）：赛事名/日期/状态、项目数、报名计数、冲突数、
  场次状态分布、筹备清单完成度——每次用户提问**前置刷新**（单查询，毫秒级）；
- 管理员身份 = 会话钳制（登录时绑定的 comp_id），切换赛事 = 新会话；
- 快照与工具口径一致（同一批查询函数），模型「看到的」和「查到的」永远同源。

## 6. 部署与运行时（新依赖：vendor 化 Node）

1. 生产机无 Node → **vendor 化**：Node LTS 官方二进制解包到
   `~/dancesport-service/runtime/node/`（不改 apt、不进 PATH，删除即卸载）。
2. `ai-agent/`（sidecar）：`package.json` 锁 pi SDK 版本；部署时 `npm ci --omit=dev`
   （bigmodel 可达性已实测，npm registry 同理需一次实测）。
3. sidecar 由 FastAPI 启动时以子进程拉起（`runtime/node/bin/node ai-agent/agent.mjs`），
   绑定 `127.0.0.1:8322`，互证令牌取 `.env` 的 `DSPORT_AI_SIDECAR_TOKEN`；崩溃由父进程
   重启（指数退避），应用退出时回收——**systemd 单元仍只有一个**。
4. `.env` 追加：`DSPORT_AI_SIDECAR_PORT=8322`、`DSPORT_AI_SIDECAR_TOKEN=<随机串>`；
   既有 `DSPORT_AI_KEY/BASE/MODEL/FALLBACK` 透传给 pi provider 配置。

## 7. 两个实现前置验证点（动工第一步，不通过则走备选）

| # | 验证 | 不通过的备选 |
| --- | --- | --- |
| V1 | pi SDK 支持**会话中途动态增删工具**（select_playbook 之后激活数据工具） | 备选：剧本选中即**重建会话**——以「基线 + router 索引 + 剧本要点 + 已激活工具 + 可见历史」新建 pi 会话续跑（router 索引随选随带，体验等价） |
| V2 | pi SDK 支持**动态注入剧本要点到系统上下文** | 备选同上：重建会话时一并注入 |

## 8. 测试与验收

- L1（LLM/sidecar 用桩）：路由唯一性（一次只选一套）；激活可见性（tools 参数只含已激活
  skill 的工具）；写工具钳制（伪造 comp_id 忽略）、confirm 门（未带 confirm 的 delete 拒绝）、
  写后回读；限流 429；非管理员 401/403；sidecar 崩溃重启与降级链。
- UI：侧边栏在 7 个管理页可用；裁判/检录/报名页无入口；API 直调 401/403。
- 验收场景（人工，≥90%）：「加三个新人组单项全双人」→ 6 项目生成且形式=双人；
  「解释冲突并给出依据」；「开放报名限 2 项」→ 设置生效回读正确；「筹备还差什么」→
  对照筹备清单与 doctor 结论。

## 9. 明确不做（MVP 边界）

记忆/摘要/跨会话个性化；比赛日写操作（开赛/发布/检录改动——只读可查）；多代理；对话落盘；
热重载（改剧本/技能重启 sidecar，秒级）。

## 10. 开放问题

1. pi SDK 具体包名与动态工具 API 以 V1 实测为准（pi.dev SDK 文档），方案已备等价备选；
2. 写工具清单是否要「比赛日写操作」——本版明确排除，若 MVP 演示需要发布动作，单独点名加
   `publish_event`(W, confirm)；
3. npm registry 在生产机的可达性（部署时实测；不通则本地 `npm ci` 后整目录 rsync）。

---

## 11. v5 架构（R171 实施版）：官方 pi-web-ui 浏览器 Agent

v4 的 Node sidecar（pi SDK 会话在服务端、自研 ndjson UI 协议）在真机验证中暴露两类问题：
自研流式 UI 难以覆盖 pi 的全部消息帧（thinking/工具调用/错误），且 sidecar 冷启动与
会话生命周期维护复杂。v5 直接采用 pi 官方 Web 组件栈，**Agent 跑在浏览器里**：

```
浏览器（管理页抽屉 iframe：/static/ai-frame.html）
├─ 官方 <agent-interface>（@mariozechner/pi-web-ui，thinking 块/工具卡/流式/markdown 全官方渲染）
├─ pi Agent（@mariozechner/pi-agent-core）
│   ├─ streamFn = streamProxy → POST /api/stream（同源 cookie 鉴权）
│   └─ tools[].execute → POST /api/ai/tool（服务端钳制执行）
└─ 产物：static/ai-ui.bundle.js（esbuild，1033KB）+ ai-ui.css（构建：ai-agent/ui/build.mjs）

FastAPI
├─ GET  /api/ai/bootstrap — router skill + 赛事快照的 system_prompt + 按身份过滤的工具目录
├─ POST /api/stream — 反代 127.0.0.1:$DSPORT_AI_PROXY_PORT/api/stream（llm-proxy，持 key）
└─ POST /api/ai/tool — dispatch_tool（comp_id 钳制 / confirm 门 / _audit 不变）

ai-agent/llm-proxy.mjs（Node，~130 行，仅运行时依赖 @mariozechner/pi-ai）
└─ POST /api/stream：环回 + 令牌互证 → pi-ai streamSimple(bigmodel) →
   逐行 "data: {事件}"（按 streamProxy 协议剥离 partial 字段），模型 id 白名单
```

四层架构保留：router skill 即 systemPrompt；playbook/skill 经 select_playbook 返回操作要点
（可选引导，不再是工具闸门——工具按身份常驻可见，模型直接调用最可靠）；tools 全部沿用。

踩坑记录（复现时注意）：
- pi-web-ui 组件 renderRoot 是 **light DOM**（createRenderRoot(){return this}）→ 样式必须
  独立 iframe 文档承载，直接嵌入宿主页会被 Tailwind 全量污染。
- lit `@property` 按引用比较，而 pi-agent-core 对 `state.messages` 原地 push → 界面永不刷新；
  客户端需订阅事件后复制数组换引用。
- `<markdown-block>` 由 artifacts 链注册；深度 import 组件时必须补
  `import "@mariozechner/mini-lit/dist/MarkdownBlock.js"`（CodeBlock 同理）。
- streamProxy 响应为逐行 `data: {json}`（非 SSE 空行分隔），事件需按
  ProxyAssistantMessageEvent 剥离 partial/toolCall/message 字段。
- 模型在多轮失败后会带着污染上下文反复确认；服务端 guide 应写明「一次调用生成全部组合」、
  「勿凭记忆编造 id」等硬约束，配合工具端防呆（NO_DATA）纠偏。

验收（R171 浏览器 + 真实 LLM 全链路）：总管理员 AI 创建赛事 → 赛事管理员 AI 批量设项
（{组别}×{舞种} 一次 6 项）→ AI 开放报名 → 公开报名 → AI 审核通过 + 编入正式名单，
DB 全量断言通过；L1 141 passed。
