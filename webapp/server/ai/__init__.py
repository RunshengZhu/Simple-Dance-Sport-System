#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""AI 助手包：四层数据 + 工具执行 + pi sidecar 生命周期管理（v4 方案）。

- 数据层（catalog）：playbooks / skills 的 Markdown 装载、Router、剧本激活；
- 工具层（tools）：只读 + 筹备写工具，comp_id 钳制、类型化错误、confirm 门；
- sidecar（本模块）：pi agent Node 子进程拉起 / 健康 / chat 中继（业务在 Python 侧执行）。
"""
import json
import os
import shutil
import subprocess
import time
import urllib.error
import urllib.request

from server import db

from . import catalog, tools as tools_mod

_PROC = None
_READY = False
_TOKEN = ""
_PORT = 0
_CALLBACK_BASE = ""
_STARTED_AT = 0.0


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


def _agent_dir():
    return os.environ.get("DSPORT_AI_AGENT_DIR",
                          os.path.join(_sidecar_dir(), "config"))


def _write_config(router_text):
    """生成 sidecar 运行配置：models.json（含 key，0600）/ SYSTEM.md / tool-catalog.json。"""
    cfg = _agent_dir()
    os.makedirs(cfg, exist_ok=True)
    models = {"providers": {"bigmodel": {
        "baseUrl": os.environ.get("DSPORT_AI_BASE", "https://open.bigmodel.cn/api/paas/v4"),
        "api": "openai-completions",
        "apiKey": os.environ.get("DSPORT_AI_KEY", ""),
        "models": [{"id": os.environ.get("DSPORT_AI_MODEL", "glm-4.7-flashx")},
                   {"id": "glm-4.7-flash"}],
    }}}
    with open(os.path.join(cfg, "models.json"), "w", encoding="utf-8") as f:
        json.dump(models, f, ensure_ascii=False, indent=1)
    os.chmod(os.path.join(cfg, "models.json"), 0o600)
    persona = "\n".join([
        "你是体育舞蹈赛事筹备助手，服务对象是赛事管理员（总管理员与绑定本赛事的赛事管理员）。",
        "当前赛事与管理员身份由系统在会话上下文注入，你只能查看与修改当前赛事的数据。",
        "", router_text,
    ])
    with open(os.path.join(cfg, "SYSTEM.md"), "w", encoding="utf-8") as f:
        f.write(persona)
    with open(os.path.join(cfg, "tool-catalog.json"), "w", encoding="utf-8") as f:
        json.dump(catalog.skill_catalog_for_sidecar(), f, ensure_ascii=False, indent=1)


def ensure_sidecar():
    """拉起 pi sidecar 子进程（幂等）。返回 True=就绪；False=未配置或启动失败。"""
    global _PROC, _READY, _TOKEN, _PORT, _CALLBACK_BASE, _STARTED_AT
    if _READY and _PROC and _PROC.poll() is None:
        return True
    # R170c：进程活着但不 READY——杀掉旧进程再重 spawn（上次 health 超时残留会占住端口）
    if _PROC and _PROC.poll() is None:
        _PROC.terminate()
        try:
            _PROC.wait(timeout=5)
        except Exception:
            _PROC.kill()
    port = os.environ.get("DSPORT_AI_SIDECAR_PORT", "")
    if not port or not os.environ.get("DSPORT_AI_KEY"):
        return False          # 未配置 AI（无 key / 无端口）→ 功能静默降级
    _PORT = int(port)
    _TOKEN = os.environ.get("DSPORT_AI_SIDECAR_TOKEN") or \
        os.urandom(16).hex()
    _CALLBACK_BASE = os.environ.get("DSPORT_AI_CALLBACK_BASE",
                                    "http://127.0.0.1:" + os.environ.get("DSPORT_PORT", "8321"))
    _write_config(catalog.router_skill_text())

    sdir = _sidecar_dir()
    node_bin = os.environ.get("DSPORT_NODE", "node")
    if not os.path.isfile(os.path.join(sdir, "node_modules", "@earendil-works", "pi-coding-agent", "package.json")):
        return False          # 依赖未安装（部署接线完成前静默降级）
    env = dict(os.environ,
               DSPORT_AI_SIDECAR_PORT=str(_PORT),
               DSPORT_AI_SIDECAR_TOKEN=_TOKEN,
               DSPORT_AI_AGENT_DIR=_agent_dir(),
               DSPORT_AI_TOOL_CATALOG=os.path.join(_agent_dir(), "tool-catalog.json"),
               DSPORT_AI_CALLBACK_BASE=_CALLBACK_BASE)
    _PROC = subprocess.Popen([node_bin, os.path.join(sdir, "agent.mjs")], cwd=sdir, env=env,
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    _STARTED_AT = time.time()
    deadline = time.time() + 30
    while time.time() < deadline:
        if _PROC.poll() is not None:
            return False
        try:
            req = urllib.request.Request(_sidecar_url("/health"))
            req.add_header("X-Sidecar-Token", _TOKEN)
            with urllib.request.urlopen(req, timeout=2) as r:
                if r.status == 200:
                    _READY = True
                    # R170c 预热：强制 pi SDK 加载（首次 createAgentSession 冷启动 >30s）
                    try:
                        sidecar_create("_warmup_" + str(int(time.time())), "")
                    except Exception:
                        pass
                    return True
        except Exception:
            pass
        time.sleep(0.4)
    return False


def _sidecar_url(path):
    return "http://127.0.0.1:%d%s" % (_PORT, path)


def sidecar_create(session_id, system_text):
    body = {"session_id": session_id, "system": system_text,
            "initial_active": ["select_playbook"]}
    req = urllib.request.Request(_sidecar_url("/session/create"), method="POST")
    req.add_header("Content-Type", "application/json")
    req.add_header("X-Sidecar-Token", _TOKEN)
    with urllib.request.urlopen(req, data=json.dumps(body).encode(), timeout=120) as r:
        return json.loads(r.read())


def sidecar_chat_stream(session_id, message):
    """转发一轮对话；逐行产出 pi 事件（dict）。网络异常按降级处理（yield done degraded）。"""
    req = urllib.request.Request(_sidecar_url("/chat"), method="POST")
    req.add_header("Content-Type", "application/json")
    req.add_header("X-Sidecar-Token", _TOKEN)
    body = json.dumps({"session_id": session_id, "message": message}).encode()
    try:
        with urllib.request.urlopen(req, data=body, timeout=180) as r:
            for raw in r:
                line = raw.decode("utf-8", "replace").strip()
                if line:
                    try:
                        yield json.loads(line)
                    except ValueError:
                        pass
    except Exception as e:
        yield {"type": "done", "text": "", "degraded": True, "error": str(e)[:200]}


def sidecar_reset(session_id):
    try:
        req = urllib.request.Request(_sidecar_url("/session/reset"), method="POST")
        req.add_header("Content-Type", "application/json")
        req.add_header("X-Sidecar-Token", _TOKEN)
        urllib.request.urlopen(req, data=json.dumps({"session_id": session_id}).encode(), timeout=10)
    except Exception:
        pass


def shutdown_sidecar():
    global _PROC, _READY
    if _PROC and _PROC.poll() is None:
        try:
            _PROC.send_signal(signal.SIGTERM)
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


# ---- 会话管理（FastAPI 端点使用） ----
_CREATED = set()


def current_token():
    return _TOKEN


def new_session_id(comp_id, actor):
    import uuid
    return "%d:%s:%s" % (comp_id, actor, uuid.uuid4().hex[:12])


def session_belongs(session_id, comp_id, actor):
    return bool(session_id) and session_id.startswith("%d:%s:" % (comp_id, actor))


def ensure_session(session_id, is_total_admin=True):
    """会话首次使用时装载（system = router skill 全文；快照按轮次随消息注入）。"""
    if session_id in _CREATED:
        return
    sidecar_create(session_id, catalog.router_skill_text(is_total_admin))
    _CREATED.add(session_id)
