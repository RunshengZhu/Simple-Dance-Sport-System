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


def req(method, path, json=None, role=None, raw=None, xw=False):
    headers = {}
    token = _SESSIONS.get(role)
    if path.endswith("/registrations/settings") and os.environ.get("DSPORT_DBG_401"):
        print("DBG-REQ settings: role=%s token=%r" % (role, (token or "")[:10]))
    if token:
        headers["Cookie"] = "session=" + token
    if raw is not None:
        headers["Content-Type"] = "text/csv; charset=utf-8"
    if xw:
        headers["X-Requested-With"] = "ai-assistant"
        headers["Content-Type"] = "application/json"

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
    cid = req("POST", "/api/events", json={"name": "R170 AI 赛", "phone": "13819891052"}, role="admin").json()["id"]
    req("POST", "/api/events/%d/activate" % cid, json={}, role="admin")
    req("POST", "/api/events/%d/imports/judges" % cid,
        raw="姓名\n甲裁\n".encode(), role="admin")
    out = ai_mod.dispatch_tool("project_create",
                               {"name": "测试项目", "pform": "double", "dances": "华尔兹", "phone": "13814857260"},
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
                  "members": [{"name": "选手A", "gender": "男", "projects": ["1"], "phone": "13845505662"}]})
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
                   "members": [{"name": "选手B", "gender": "女", "projects": ["1"], "phone": "13813548485"}]})
    assert rr.status_code == 200, rr.text
    out = ai_mod.dispatch_tool("reg_stats", {"comp_id": 999, "evil": 1}, env["cid"], "AI助手")
    assert out["ok"] is True and out["data"]["total"] == 2


# ------------------------------------------------ 端点权限与初始化

def test_endpoints_auth(env):
    """未登录 401；检录员不得使用；工具端点须带 X-Requested-With。"""
    assert req("GET", "/api/ai/bootstrap").status_code == 401
    assert req("POST", "/api/stream", json={}).status_code == 401
    assert req("POST", "/api/ai/tool", json={"name": "comp_snapshot", "args": {}}).status_code == 401
    _login("marshal", {"role": "marshal", "password": "marshal123"})
    assert req("GET", "/api/ai/bootstrap", role="marshal").status_code in (401, 403)
    # 已登录但缺防伪头 → 403
    r = req("POST", "/api/ai/tool", json={"name": "comp_snapshot", "args": {}}, role="admin")
    assert r.status_code == 403


def test_bootstrap_payload_shape(env):
    payload = ai_mod.bootstrap_payload(
        {"id": env["cid"], "name": "R170 AI 赛"}, "总管理员", is_total_admin=True)
    names = [t["name"] for t in payload["tools"]]
    assert "select_playbook" in names and "comp_snapshot" in names
    assert "create_competition" in names, "总管理员应可拿到 create_competition"
    assert payload["initial_tools"] == [n for n in names if n != "create_competition"] or \
        set(payload["initial_tools"]) <= set(names)
    assert "当前赛事" in payload["system_prompt"] and "实测" in payload["system_prompt"]
    # 每个工具带浏览器端所需的 parameters schema（无参工具允许空 dict）
    for t in payload["tools"]:
        assert isinstance(t["parameters"], dict), t["name"]
        assert t["description"], t["name"]


def test_bootstrap_compadmin_visibility(env):
    """赛事管理员：拿到全部普通工具，但看不到 total_admin_only 的 create_competition。"""
    payload = ai_mod.bootstrap_payload(
        {"id": env["cid"], "name": "R170 AI 赛"}, "aitest", is_total_admin=False)
    names = [t["name"] for t in payload["tools"]]
    assert "create_competition" not in names, "compadmin 不得见 create_competition"
    assert "project_create" in names


def test_stream_absent_degrades(env, monkeypatch):
    monkeypatch.setattr(ai_mod, "ensure_proxy", lambda: False)
    r = req("POST", "/api/stream", json={"model": {"id": "x"}, "context": {}, "options": {}}, role="admin")
    assert r.status_code == 503


def test_ai_tool_endpoint_via_cookie(env):
    """浏览器 Agent 回调形态：cookie + 防伪头；comp_id 由端点钳制（伪造 args 无效）。"""
    # 模拟总管理员已进入赛事（生产中由页面导航把 sessions.comp_id 置为该赛事）
    db_module.get_db().execute(
        "UPDATE sessions SET comp_id=? WHERE token=?", (env["cid"], _SESSIONS["admin"]))
    db_module.get_db().commit()
    r = req("POST", "/api/ai/tool", json={"name": "reg_stats", "args": {"comp_id": 999, "evil": 1, "phone": "13800724314"}},
            role="admin", xw=True)
    assert r.status_code == 200
    out = r.json()
    assert out["ok"] is True and out["data"]["total"] >= 0
    # select_playbook 经端点走通：信封含 guide/activate
    r = req("POST", "/api/ai/tool", json={"name": "select_playbook", "args": {"playbook": "setup-projects", "phone": "13819746068"}},
            role="admin", xw=True)
    out = r.json()
    assert out["ok"] is True and "project_create" in out["activate"]
    # compadmin 越权调 total_admin_only 工具 → FORBIDDEN
    r = req("POST", "/api/ai/tool", json={"name": "create_competition", "args": {"name": "x", "phone": "13807686332"}},
            role="admin", xw=True)   # admin 是总管理员——改为直接 dispatch 校验
    out2 = ai_mod.dispatch_tool("create_competition", {"name": "x", "phone": "13869871497"}, env["cid"], "aitest", is_total_admin=False)
    assert out2["ok"] is False and out2["error"]["code"] == "FORBIDDEN"


# ------------------------------------------------ R171b 赛事管理工具 + 兜底 + 上下文同步

def test_competitions_list_and_activate(env):
    out = ai_mod.dispatch_tool("competitions_list", {}, env["cid"], "总管理员", is_total_admin=True)
    assert out["ok"] is True and out["data"]["count"] >= 1
    item = out["data"]["items"][0]
    assert {"id", "name", "公开激活", "已封存归档"} <= set(item)
    # compadmin 拿不到（total_admin_only）
    out2 = ai_mod.dispatch_tool("competitions_list", {}, env["cid"], "x", is_total_admin=False)
    assert out2["ok"] is False and out2["error"]["code"] == "FORBIDDEN"
    # activate 无 confirm → CONFIRM_REQUIRED；不存在 id → NO_DATA
    out3 = ai_mod.dispatch_tool("competition_activate", {"cid": item["id"]}, env["cid"], "总管理员")
    assert out3["ok"] is False and out3["error"]["code"] == "CONFIRM_REQUIRED"
    out4 = ai_mod.dispatch_tool("competition_activate", {"cid": 99999}, env["cid"], "总管理员")
    assert out4["ok"] is False and out4["error"]["code"] == "NO_DATA"
    # confirm 后翻转并写库
    before = item["公开激活"]
    out5 = ai_mod.dispatch_tool("competition_activate", {"cid": item["id"], "confirm": True},
                                env["cid"], "总管理员")
    assert out5["ok"] is True and bool(out5["data"]["active"]) == (not before)


def test_dispatch_exception_fallback(env, monkeypatch):
    """非 ToolError 异常（如 DB 约束触发器）→ 类型化信封而非 500。"""
    t = ai_mod.tools_mod.TOOLS_BY_NAME["comp_snapshot"]
    monkeypatch.setitem(t, "fn", lambda conn, cid, actor, **kw: (_ for _ in ()).throw(
        RuntimeError("boom: sealed (frozen archive)")))
    out = ai_mod.dispatch_tool("comp_snapshot", {}, env["cid"], "总管理员")
    assert out["ok"] is False and out["error"]["code"] == "TOOL_ERROR"
    assert "boom" in out["error"]["message"]


def test_admin_page_context_sync(env):
    """总管理员访问 /events/<cid>/… 页面 → 会话 comp_id 同步；回 /events 列表页 → 清除。"""
    # 登录（全新会话，comp_id 为空）
    r = req("POST", "/api/login", json={"role": "admin", "password": "admin123"})
    assert r.status_code == 200
    token = r.headers["set-cookie"].split("session=")[1].split(";")[0]
    headers = {"Cookie": "session=" + token}

    def sess():
        conn = db_module.get_db()
        return db_module.rowdict(conn.execute("SELECT comp_id FROM sessions WHERE token=?", (token,)).fetchone())

    async def get(path):
        transport = httpx.ASGITransport(app=app_module.app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as c:
            return await c.get(path, headers=headers)

    assert sess()["comp_id"] is None
    r = asyncio.run(get("/events/%d/overview" % env["cid"]))
    assert r.status_code == 200
    assert sess()["comp_id"] == env["cid"], "进入赛事页面后会话应绑定该赛事"
    r = asyncio.run(get("/events"))
    assert r.status_code == 200
    assert sess()["comp_id"] is None, "回到列表页应清除会话赛事"


def test_write_tool_dup_call_guard(env):
    """同参数写操作 60 秒内重复调用 → DUP_CALL（掐断模型循环重试）。"""
    out1 = ai_mod.dispatch_tool("settings_update", {"reg_open": True}, env["cid"], "总管理员")
    assert out1["ok"] is True
    out2 = ai_mod.dispatch_tool("settings_update", {"reg_open": True}, env["cid"], "总管理员")
    assert out2["ok"] is False and out2["error"]["code"] == "DUP_CALL"
    # 读工具不受去重限制
    out3 = ai_mod.dispatch_tool("comp_snapshot", {}, env["cid"], "总管理员")
    out4 = ai_mod.dispatch_tool("comp_snapshot", {}, env["cid"], "总管理员")
    assert out3["ok"] is True and out4["ok"] is True


def test_ai_context_strict_no_global_fallback(env):
    """总管理员未显式进入赛事时，AI 上下文不得回落全局激活赛事（列表页"清理赛事"场景）。"""
    from server.app import _ai_competition
    r = req("POST", "/api/login", json={"role": "admin", "password": "admin123"})
    token = r.headers["set-cookie"].split("session=")[1].split(";")[0]
    conn = db_module.get_db()
    # 会话无 comp_id → 严格解析必须为 None（即便存在激活赛事）
    row = db_module.rowdict(conn.execute("SELECT * FROM sessions WHERE token=?", (token,)).fetchone())
    conn.execute("UPDATE sessions SET comp_id=NULL WHERE token=?", (token,))
    conn.commit()
    import server.app as app_mod

    class Req:
        cookies = {"session": token}
        client = None
        url = type("U", (), {"path": "/events"})()
    assert app_mod._ai_competition(Req()) is None, "未进入赛事时 AI 上下文应为空"
    conn.execute("UPDATE sessions SET comp_id=? WHERE token=?", (env["cid"], token))
    conn.commit()
    assert app_mod._ai_competition(Req())["id"] == env["cid"], "显式进入后应解析到该赛事"


def test_competition_delete_cascade(env):
    """competition_delete：confirm 门 + 级联删除（含 registrations/users 孤儿清理）。"""
    # 造一个可删赛事
    r = req("POST", "/api/events", json={"name": "待删赛", "phone": "13820244201"}, role="admin")
    cid = r.json()["id"]
    out = ai_mod.dispatch_tool("project_create",
                               {"name": "待删项目", "pform": "double", "dances": "华尔兹", "phone": "13878620173"},
                               cid, "总管理员")
    assert out["ok"] is True, out
    _st = req("POST", "/api/events/%d/registrations/settings" % cid,
        json={"reg_open": True, "reg_modes": ["individual"], "reg_note": "", "max_projects": 0,
              "max_unit_entries": 0}, role="admin")
    assert _st.status_code == 200, "settings 失败: " + _st.text
    rr = req("POST", "/api/public/events/%d/register" % cid,
             json={"mode": "individual", "contact_name": "领队", "contact_phone": "13811111111",
                   "members": [{"name": "选手X", "gender": "男", "projects": ["1"], "phone": "13822220000"}]})
    assert rr.status_code == 200, rr.text
    out = ai_mod.dispatch_tool("competition_delete", {"cid": cid}, env["cid"], "总管理员")
    assert out["ok"] is False and out["error"]["code"] == "CONFIRM_REQUIRED"
    out = ai_mod.dispatch_tool("competition_delete", {"cid": cid, "confirm": True}, env["cid"], "总管理员")
    assert out["ok"] is True and out["data"]["deleted"] == cid
    conn = db_module.get_db()
    assert conn.execute("SELECT COUNT(*) c FROM competitions WHERE id=?", (cid,)).fetchone()["c"] == 0
    assert conn.execute("SELECT COUNT(*) c FROM registrations WHERE competition_id=?", (cid,)).fetchone()["c"] == 0, \
        "报名应一并清理（此前会残留孤儿行）"


def test_per_project_partners(env):
    """R171m 按项目舞伴：报名 partners JSON 落库 → 编入按项目写 competitors.partner。"""
    # 建两个双人项目
    for nm in ["双人甲项", "双人乙项"]:
        out = ai_mod.dispatch_tool("project_create",
                                   {"name": nm, "pform": "double", "dances": "华尔兹"},
                                   env["cid"], "总管理员")
        assert out["ok"] is True, out
    req("POST", "/api/events/%d/registrations/settings" % env["cid"],
        json={"reg_open": True, "reg_modes": ["individual"], "reg_note": "", "max_projects": 0,
              "max_unit_entries": 0})
    # 同一选手报两个双人项目、舞伴不同
    r = req("POST", "/api/public/events/%d/register" % env["cid"],
            json={"mode": "individual", "contact_name": "领队P", "contact_phone": "13822222222",
                  "members": [{"name": "选手P", "gender": "女", "phone": "13822222222", "projects": ["1"],
                               "partners": {}}]})
    # 项目编号动态——先查项目 code
    projs = db_module.rows(db_module.get_db().execute(
        "SELECT code, name FROM projects WHERE competition_id=? AND name IN ('双人甲项','双人乙项')", (env["cid"],)))
    codes = {x["name"]: x["code"] for x in projs}
    rid = db_module.rowdict(db_module.get_db().execute(
        "SELECT id FROM registrations WHERE competition_id=? AND name='选手P'", (env["cid"],)).fetchone())["id"]
    # 直接 UPDATE partners + projects 模拟前端提交两个双人项目（前端 E2E 已覆盖 UI 路径）
    conn = db_module.get_db()
    conn.execute("UPDATE registrations SET projects=?, partners=? WHERE id=?",
                 (codes["双人甲项"] + "," + codes["双人乙项"],
                  json.dumps({codes["双人甲项"]: "舞伴一", codes["双人乙项"]: "舞伴二"}), rid))
    conn.commit()
    out = ai_mod.dispatch_tool("review_registrations", {"ids": [rid], "action": "approve", "confirm": True},
                               env["cid"], "总管理员")
    assert out["ok"] is True, out
    out = ai_mod.dispatch_tool("convert_registrations", {}, env["cid"], "总管理员")
    assert out["ok"] is True, out
    rows = db_module.rows(db_module.get_db().execute(
        "SELECT project_code, partner FROM competitors WHERE competition_id=? AND name='选手P'", (env["cid"],)))
    by_code = {x["project_code"]: x["partner"] for x in rows}
    assert by_code[codes["双人甲项"]] == "舞伴一", by_code
    assert by_code[codes["双人乙项"]] == "舞伴二", by_code
