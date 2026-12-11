#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""AI 助手包（R171 浏览器 Agent 架构）。

- UI：官方 pi-web-ui <agent-interface>（ai-agent/ui 构建为 static/ai-ui.bundle.js）；
- Agent：pi-agent-core 在浏览器运行，LLM 流量经 /api/stream 反代到本模块拉起的
  ai-agent/llm-proxy.mjs（pi-ai streamSimple → bigmodel，key 不出服务端）；
- 工具：服务端执行（dispatch_tool：comp_id 钳制 / confirm 门 / 审计），浏览器 fetch 回调 /api/ai/tool；
- bootstrap：router skill + 当前赛事快照组装 system_prompt，工具目录按身份过滤下发。
"""
import json
import os
import subprocess
import time
import urllib.request

from server import db

from . import catalog, tools as tools_mod

_PROC = None
_READY = False
_TOKEN = ""
_PORT = 0


def _server_root():
    # <repo>/webapp/server/ai/__init__.py → 上三级；生产为 ~/dancesport-service/server/ai → 上三级同样成立
    return os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


def _sidecar_dir():
    """定位 ai-agent 目录：生产为 dancesport-service/ai-agent（server 的兄弟）；
    本地为 repo/ai-agent（webapp 的兄弟）。按 node_modules 存在性探测。"""
    env = os.environ.get("DSPORT_AI_SIDECAR_DIR")
    if env:
        return env
    sr = _server_root()
    candidates = [os.path.join(sr, "ai-agent"),
                  os.path.join(os.path.dirname(sr), "ai-agent")]
    for c in candidates:
        if os.path.isdir(os.path.join(c, "node_modules")):
            return c
    return candidates[0]


def _proxy_port():
    raw = os.environ.get("DSPORT_AI_PROXY_PORT") or os.environ.get("DSPORT_AI_SIDECAR_PORT") or ""
    return raw.strip()


def _proxy_url(path):
    return "http://127.0.0.1:%d%s" % (_PORT, path)


def ensure_proxy():
    """拉起 llm-proxy 子进程（幂等）。返回 True=就绪；False=未配置或启动失败。"""
    global _PROC, _READY, _TOKEN, _PORT
    if _READY and _PROC and _PROC.poll() is None:
        return True
    if _PROC and _PROC.poll() is None:      # 残留进程先清（可能占用端口）
        _PROC.terminate()
        try:
            _PROC.wait(timeout=5)
        except Exception:
            _PROC.kill()
    port = _proxy_port()
    if not port or not os.environ.get("DSPORT_AI_KEY"):
        return False          # 未配置 AI（无 key / 无端口）→ 功能静默降级
    _PORT = int(port)
    _TOKEN = os.environ.get("DSPORT_AI_SIDECAR_TOKEN") or os.urandom(16).hex()

    sdir = _sidecar_dir()
    node_bin = os.environ.get("DSPORT_NODE", "node")
    if not os.path.isfile(os.path.join(sdir, "node_modules", "@mariozechner", "pi-ai", "package.json")):
        return False          # 依赖未安装（部署接线完成前静默降级）
    env = dict(os.environ,
               DSPORT_AI_PROXY_PORT=str(_PORT),
               DSPORT_AI_PROXY_TOKEN=_TOKEN)
    # stderr 落盘（模型切换/上游错误可观测）
    log_path = os.path.join(sdir, "llm-proxy.log")
    log_fh = open(log_path, "ab", buffering=0)
    _PROC = subprocess.Popen([node_bin, os.path.join(sdir, "llm-proxy.mjs")], cwd=sdir, env=env,
                             stdout=log_fh, stderr=log_fh,
                             stdin=subprocess.DEVNULL)
    deadline = time.time() + 10
    while time.time() < deadline:
        if _PROC.poll() is not None:
            return False
        try:
            req = urllib.request.Request(_proxy_url("/health"))
            req.add_header("X-Proxy-Token", _TOKEN)
            with urllib.request.urlopen(req, timeout=2) as r:
                if r.status == 200:
                    _READY = True
                    return True
        except Exception:
            pass
        time.sleep(0.3)
    return False


def proxy_token():
    return _TOKEN


def shutdown_proxy():
    global _PROC, _READY
    if _PROC and _PROC.poll() is None:
        try:
            _PROC.terminate()
            _PROC.wait(timeout=5)
        except Exception:
            try:
                _PROC.kill()
            except Exception:
                pass
    _PROC, _READY = None, False


def dispatch_tool(name, args, comp_id, actor, audit_fn=None, ip="", is_total_admin=True):
    return tools_mod.dispatch_tool(name, args, comp_id, actor, audit_fn=audit_fn, ip=ip,
                                   is_total_admin=is_total_admin)


def bootstrap_payload(comp, actor, is_total_admin):
    """浏览器端初始化数据：模型 id / system_prompt（router skill + 快照）/ 工具目录。"""
    tools = []
    for t in tools_mod.TOOLS:
        if t.get("total_admin_only") and not is_total_admin:
            continue
        tools.append({"name": t["name"], "label": t["description"][:24],
                      "description": t["description"], "parameters": t["schema"]})
    # 工具常驻可见（按身份过滤后的全部）：模型直接调用最可靠；
    # select_playbook 保留为可选的剧本指引（多步任务的操作要点），不再是工具闸门。
    initial = [t["name"] for t in tools]

    persona_lines = [
        "你是体育舞蹈赛事筹备助手，服务对象是赛事管理员（总管理员与绑定本赛事的赛事管理员）。",
        "当前赛事与管理员身份由系统在会话上下文注入，你只能查看与修改当前赛事的数据。",
    ]
    if is_total_admin and comp:
        persona_lines.append(
            "总管理员当前正处在赛事「%s」(id=%d) 内（进入方式：赛事管理页点击赛事名）——"
            "对当前赛事的筹备操作直接执行；管理其他赛事请引导用户回「赛事管理」页切换。"
            % (comp.get("name", ""), comp.get("id", 0)))
    elif is_total_admin:
        persona_lines.append(
            "总管理员当前未进入任何赛事（赛事管理页点击赛事名即可进入其上下文）。"
            "全局赛事管理：competitions_list 列出全部赛事、create_competition 创建、"
            "competition_activate 切换公开入口、competition_delete 删除（不可恢复，需确认）——"
            "这些操作不依赖当前赛事上下文，可直接执行。")
    persona_lines.append("")
    persona_lines.append(catalog.router_skill_text(is_total_admin))
    persona = "\n".join(persona_lines)
    if comp:
        try:
            snap = dispatch_tool("comp_snapshot", {}, comp["id"], actor)["data"]
            persona += "\n\n【当前赛事（实测）】" + json.dumps(snap, ensure_ascii=False)[:2000]
        except Exception:
            pass
    elif is_total_admin:
        persona += "\n\n【当前状态】暂无激活赛事——可用 create_competition 工具创建。"
    return {
        "model": os.environ.get("DSPORT_AI_MODEL", "glm-4.7-flashx"),
        "system_prompt": persona,
        "tools": tools,
        "initial_tools": initial,
    }
