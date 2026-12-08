#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""R170 AI 助手 MVP 回归：四层数据 / 工具钳制与 confirm 门 / 端点权限 / sidecar 中继（桩）。

不依赖真实 LLM 与 Node：sidecar 交互在测试内打桩；权限与数据正确性全部覆盖。
"""
import json
import os
import sys
import tempfile

if "server.app" not in sys.modules:
    _TMP = tempfile.mkdtemp(prefix="dsh-r170-")
    os.environ["DSPORT_DB"] = os.path.join(_TMP, "test.db")
    os.environ["DSPORT_FILES_DIR"] = os.path.join(_TMP, "files")

import asyncio  # noqa: E402
import httpx  # noqa: E402
import pytest  # noqa: E402

from server import ai as ai_mod  # noqa: E402
from server import app as app_module, db as db_module  # noqa: E402

db_module.init_db()
_SESSIONS = {}


def req(method, path, json=None, role=None, raw=None):
    headers = {}
    token = _SESSIONS.get(role)
    if token:
        headers["Cookie"] = "session=" + token
    if raw is not None:
        headers["Content-Type"] = "text/csv; charset=utf-8"

    async def _run():
        transport = httpx.ASGITransport(app=app_module.app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as c:
            return await c.request(method, path, json=json, content=raw, headers=headers)

    return asyncio.run(_run())


def _login(slot, payload):
    r = req("POST", "/api/login", json=payload)
    assert r.status_code == 200, r.text
    _SESSIONS[slot] = r.headers["set-cookie"].split("session=")[1].split(";")[0]


@pytest.fixture(scope="module", autouse=True)
def env():
    app_module._seed_default_accounts()   # ASGITransport 不触发 startup——手动播种默认账号
    _login("admin", {"role": "admin", "password": "admin123"})
    cid = req("POST", "/api/events", json={"name": "R170 AI 赛"}, role="admin").json()["id"]
    req("POST", "/api/events/%d/activate" % cid, json={}, role="admin")
    req("POST", "/api/events/%d/imports/judges" % cid,
        raw="姓名\n甲裁\n".encode(), role="admin")
    out = ai_mod.dispatch_tool("project_create",
                               {"name": "测试项目", "pform": "double", "dances": "华尔兹"},
                               cid, "总管理员")
    assert out["ok"] is True, out
    ai_mod.dispatch_tool("settings_update", {"reg_open": True, "reg_modes": "individual"}, cid, "总管理员")
    _login("marshal", {"role": "marshal", "password": "marshal123"})
    return {"cid": cid}


# ------------------------------------------------ 四层数据

def test_catalog_and_router(env):
    assert set(ai_mod.catalog._PLAYBOOKS) == {
        "create-competition", "setup-projects", "registration-review", "schedule-plan",
        "registration-settings", "prep-status"}
    for pb in ai_mod.catalog._PLAYBOOKS.values():
        assert pb["skills"], pb["name"] + " 无技能"
        assert pb["max_steps"] >= 4
    assert ai_mod.catalog.route_playbook("现在有多少报名冲突，帮我通过", "registrations") == "registration-review"
    assert ai_mod.catalog.route_playbook("生成新人组赛程", "") == "schedule-plan"
    assert ai_mod.catalog.route_playbook("你好", "") == ""


def test_activation_visibility_chain(env):
    act = ai_mod.catalog.playbook_activation("registration-review")
    assert "reg_stats" in act["tool_names"] and "conflicts_list" in act["tool_names"]
    assert "project_delete" not in act["tool_names"], "未激活技能的工具不得进入可见面"
    other = ai_mod.catalog.playbook_activation("setup-projects")
    assert "project_create" in other["tool_names"] and "reg_stats" not in other["tool_names"]
    assert "报名审核" in act["guide"] or "统计" in act["guide"]


# ------------------------------------------------ 工具层

def test_read_tool_no_data_envelope(env):
    out = ai_mod.dispatch_tool("reg_stats", {}, env["cid"], "AI助手")
    assert out["ok"] is False and out["error"]["code"] == "NO_DATA"


def test_write_tool_confirm_gate_and_clamp(env):
    # 造两条报名（走公开报名接口）
    req("POST", "/api/events/%d/registrations/settings" % env["cid"],
        json={"reg_open": True, "reg_modes": ["individual"], "reg_note": "", "max_projects": 0,
              "max_unit_entries": 0})
    r = req("POST", "/api/public/events/%d/register" % env["cid"],
            json={"mode": "individual", "contact_name": "领队", "contact_phone": "13800000000",
                  "members": [{"name": "选手A", "gender": "男", "projects": ["1"]}]})
    assert r.status_code == 200, r.text
    rid = db_module.rowdict(db_module.get_db().execute(
        "SELECT id FROM registrations WHERE competition_id=?", (env["cid"],)).fetchone())["id"]
    # confirm 门：未带 confirm → CONFIRM_REQUIRED 且数据不变
    out = ai_mod.dispatch_tool("review_registrations", {"ids": [rid], "action": "approve"},
                               env["cid"], "AI助手")
    assert out["ok"] is False and out["error"]["code"] == "CONFIRM_REQUIRED"
    st = db_module.rowdict(db_module.get_db().execute(
        "SELECT status FROM registrations WHERE id=?", (rid,)).fetchone())["status"]
    assert st == "pending"
    # confirm=true → 生效并回读
    out = ai_mod.dispatch_tool("review_registrations",
                               {"ids": [rid], "action": "approve", "confirm": True},
                               env["cid"], "AI助手")
    assert out["ok"] is True and out["data"]["updated"] == 1
    st = db_module.rowdict(db_module.get_db().execute(
        "SELECT status FROM registrations WHERE id=?", (rid,)).fetchone())["status"]
    assert st == "approved"


def test_comp_id_clamped_from_session(env):
    """模型伪造 comp_id / 传未知参数都无效：comp_id 由会话钳制注入，未声明参数被剥除。"""
    # comp 1 此时有 1 条报名（写测试留下）——若钳制失效返回 999 赛事的数据，这里就不是 1
    out = ai_mod.dispatch_tool("reg_stats", {"comp_id": 999, "evil": 1}, env["cid"], "AI助手")
    assert out["ok"] is True and out["data"]["total"] == 1
    rr = req("POST", "/api/public/events/%d/register" % env["cid"],
             json={"mode": "individual", "contact_name": "领队B", "contact_phone": "13800000001",
                   "members": [{"name": "选手B", "gender": "女", "projects": ["1"]}]})
    assert rr.status_code == 200, rr.text
    out = ai_mod.dispatch_tool("reg_stats", {"comp_id": 999, "evil": 1}, env["cid"], "AI助手")
    assert out["ok"] is True and out["data"]["total"] == 2


# ------------------------------------------------ 端点权限与中继

def test_chat_endpoints_auth(env):
    assert req("POST", "/api/ai/chat", json={"message": "hi"}).status_code == 401
    _login("marshal", {"role": "marshal", "password": "marshal123"})
    r = req("POST", "/api/ai/chat", json={"message": "hi"}, role="marshal")
    assert r.status_code in (401, 403), "检录员不得使用 AI 助手"


def test_chat_relay_with_stub_sidecar(env, monkeypatch):
    """sidecar 打桩：验证中继事件流与 session 透传（不依赖真实 LLM/Node）。"""
    seen = {}

    def fake_chat(session_id, message):
        seen["session_id"] = session_id
        seen["message"] = message
        yield {"type": "delta", "text": "报名共 2 条（实测）"}
        yield {"type": "tool", "names": ["reg_stats"]}
        yield {"type": "done", "text": "报名共 2 条（实测）", "degraded": False}

    monkeypatch.setattr(ai_mod, "sidecar_chat_stream", fake_chat)
    monkeypatch.setattr(ai_mod, "ensure_sidecar", lambda: True)
    monkeypatch.setattr(ai_mod, "ensure_session", lambda sid, tat=True: seen.setdefault("created", sid))

    async def _run():
        transport = httpx.ASGITransport(app=app_module.app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as c:
            return await c.post("/api/ai/chat", json={"message": "报名有多少", "page": "registrations"},
                                headers={"Cookie": "session=" + _SESSIONS["admin"]})

    r = asyncio.run(_run())
    assert r.status_code == 200
    assert "text/event-stream" in r.headers.get("content-type", "")
    body = r.text
    assert "报名共 2 条" in body and "event: end" in body
    assert seen["session_id"].startswith("%d:admin:" % env["cid"])
    assert "报名有多少" in seen["message"] and "实测" in seen["message"]   # 快照注入


def test_sidecar_absent_degrades(env, monkeypatch):
    monkeypatch.setattr(ai_mod, "ensure_sidecar", lambda: False)
    r = req("POST", "/api/ai/chat", json={"message": "hi"}, role="admin")
    assert r.status_code == 503


def test_ai_tool_internal_endpoint(env):
    # 无令牌 403
    r = req("POST", "/api/ai/tool", json={"session_id": "%d:AI助手:x" % env["cid"],
                                          "tool": "comp_snapshot", "args": {}})
    assert r.status_code == 403
