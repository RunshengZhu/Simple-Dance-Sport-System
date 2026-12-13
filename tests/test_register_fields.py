#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""R172 报名两步式：选手字段配置（性别/单位 required|optional|hidden）+ 三页路由。"""
import json
import os
import sys
import tempfile

if "server.app" not in sys.modules:
    _TMP = tempfile.mkdtemp(prefix="dsh-regfields-")
    os.environ["DSPORT_DB"] = os.path.join(_TMP, "test.db")
    os.environ["DSPORT_FILES_DIR"] = os.path.join(_TMP, "files")

import asyncio  # noqa: E402
import httpx  # noqa: E402
import pytest  # noqa: E402

from server import app as app_module, db as db_module  # noqa: E402

db_module.init_db()

_SESSIONS = {}


def req(method, path, json=None, role=None):
    headers = {}
    token = _SESSIONS.get(role)
    if token:
        headers["Cookie"] = "session=" + token

    async def _run():
        transport = httpx.ASGITransport(app=app_module.app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as c:
            return await c.request(method, path, json=json, headers=headers)

    return asyncio.run(_run())


def _login(slot, payload):
    r = req("POST", "/api/login", json=payload)
    assert r.status_code == 200, r.text
    _SESSIONS[slot] = r.headers["set-cookie"].split("session=")[1].split(";")[0]


@pytest.fixture(scope="module", autouse=True)
def env():
    _login("admin", {"role": "admin", "password": "admin123"})
    r = req("POST", "/api/events", json={"name": "字段配置赛", "date": "", "location": "", "phone": "13805510001"}, role="admin")
    cid = r.json()["id"]
    req("POST", "/api/events/%d/activate" % cid, role="admin")
    req("POST", "/api/events/%d/projects" % cid, json={"name": "华尔兹单项", "pform": "single", "phone": "13805510002"}, role="admin")
    req("POST", "/api/events/%d/projects" % cid, json={"name": "恰恰单项", "pform": "double", "phone": "13805510003"}, role="admin")
    r = req("POST", "/api/events/%d/registrations/settings" % cid,
            json={"reg_open": True, "reg_modes": ["individual", "unit"], "reg_note": "", "reg_unit_code": ""}, role="admin")
    assert r.status_code == 200
    return {"cid": cid}


def _submit(cid, payload):
    return req("POST", "/api/public/events/%d/register" % cid, json=payload)


def test_routes_three_pages(env):
    """R172 三页路由：/register 第一步、/register/projects 第二步、/register/unit 单位页。"""
    cid = env["cid"]
    for path in ("/register", "/register/projects", "/register/unit"):
        r = req("GET", "/competitions/%d%s" % (cid, path))
        assert r.status_code == 200, (path, r.status_code)
        assert "报名" in r.text
    # 第一步页含步骤导航；第二步页含报项容器
    r1 = req("GET", "/competitions/%d/register" % cid).text
    assert "reg-steps" in r1 and "填写信息" in r1
    r2 = req("GET", "/competitions/%d/register/projects" % cid).text
    assert "reg-steps" in r2 and "选择项目" in r2
    r3 = req("GET", "/competitions/%d/register/unit" % cid).text
    assert "批量导入队员" in r3


def test_settings_ind_fields_roundtrip(env):
    """R172 设置端点：ind_fields 保存与读取（GET settings 返回解析后的配置）。"""
    cid = env["cid"]
    r = req("POST", "/api/events/%d/registrations/settings" % cid,
            json={"reg_open": True, "reg_modes": ["individual"], "reg_note": "", "reg_unit_code": "",
                  "ind_fields": {"gender": "hidden", "unit": "hidden"}}, role="admin")
    assert r.status_code == 200
    r = req("GET", "/api/events/%d/registrations" % cid, role="admin")
    assert r.status_code == 200
    st = r.json()["settings"]
    assert st["ind_fields"] == {"gender": "hidden", "unit": "hidden"}, st
    # 非法值被拒之门外（保持默认）
    r = req("POST", "/api/events/%d/registrations/settings" % cid,
            json={"reg_open": True, "reg_modes": ["individual"], "reg_note": "", "reg_unit_code": "",
                  "ind_fields": {"gender": "maybe", "unit": "hidden"}}, role="admin")
    assert r.status_code == 200
    st = req("GET", "/api/events/%d/registrations" % cid, role="admin").json()["settings"]
    assert st["ind_fields"] == {"gender": "required", "unit": "hidden"}, st


def test_gender_hidden_submit(env):
    """R172 性别不收集：缺性别提交成功，落库性别为空。"""
    cid = env["cid"]
    r = req("POST", "/api/events/%d/registrations/settings" % cid,
            json={"reg_open": True, "reg_modes": ["individual"], "reg_note": "", "reg_unit_code": "",
                  "ind_fields": {"gender": "hidden", "unit": "hidden"}}, role="admin")
    assert r.status_code == 200
    r = _submit(cid, {"mode": "individual", "contact_name": "甲", "contact_phone": "13900000001",
                      "members": [{"name": "无性别选手", "phone": "13900000001", "projects": ["1"]}]})
    assert r.status_code == 200, r.text
    rows = db_module.rows(db_module.get_db().execute(
        "SELECT gender, unit_self FROM registrations WHERE competition_id=? AND name='无性别选手'", (cid,)))
    assert rows and rows[0]["gender"] == "" and rows[0]["unit_self"] == "", rows


def test_gender_required_default(env):
    """R172 默认口径（空配置）：性别必填、单位选填——存量行为不变。"""
    cid = env["cid"]
    r = req("POST", "/api/events/%d/registrations/settings" % cid,
            json={"reg_open": True, "reg_modes": ["individual"], "reg_note": "", "reg_unit_code": ""},
            role="admin")
    assert r.status_code == 200
    r = _submit(cid, {"mode": "individual", "contact_name": "乙", "contact_phone": "13900000002",
                      "members": [{"name": "缺性别选手", "phone": "13900000002", "projects": ["1"]}]})
    assert r.status_code == 400
    r = _submit(cid, {"mode": "individual", "contact_name": "乙", "contact_phone": "13900000002",
                      "members": [{"name": "缺单位选手", "gender": "女", "phone": "13900000002", "projects": ["1"]}]})
    assert r.status_code == 200, r.text   # 单位选填：缺省可过


def test_unit_required(env):
    """R172 单位必填：缺单位 400。"""
    cid = env["cid"]
    r = req("POST", "/api/events/%d/registrations/settings" % cid,
            json={"reg_open": True, "reg_modes": ["individual"], "reg_note": "", "reg_unit_code": "",
                  "ind_fields": {"gender": "optional", "unit": "required"}}, role="admin")
    assert r.status_code == 200
    r = _submit(cid, {"mode": "individual", "contact_name": "丙", "contact_phone": "13900000003",
                      "members": [{"name": "缺单位必填选手", "gender": "男", "phone": "13900000003", "projects": ["1"]}]})
    assert r.status_code == 400
    r = _submit(cid, {"mode": "individual", "contact_name": "丙", "contact_phone": "13900000003",
                      "members": [{"name": "有单位选手", "gender": "", "phone": "13900000003",
                                   "unit": "北交大", "projects": ["1"]}]})
    assert r.status_code == 200, r.text   # 性别 optional：空可过


def test_field_config_page_reflects(env):
    """R172 第一步页按配置渲染：hidden 字段不出现在页面。"""
    cid = env["cid"]
    r = req("POST", "/api/events/%d/registrations/settings" % cid,
            json={"reg_open": True, "reg_modes": ["individual"], "reg_note": "", "reg_unit_code": "",
                  "ind_fields": {"gender": "hidden", "unit": "hidden"}}, role="admin")
    assert r.status_code == 200
    html = req("GET", "/competitions/%d/register" % cid).text
    assert 'id="f2-gender"' not in html and 'id="f2-unit"' not in html
    assert 'id="f2-name"' in html and 'id="f2-phone"' in html
    # 恢复默认后两字段回归
    r = req("POST", "/api/events/%d/registrations/settings" % cid,
            json={"reg_open": True, "reg_modes": ["individual"], "reg_note": "", "reg_unit_code": ""},
            role="admin")
    assert r.status_code == 200
    html = req("GET", "/competitions/%d/register" % cid).text
    assert 'id="f2-gender"' in html and 'id="f2-unit"' in html


def test_ai_tool_settings_ind_fields(env):
    """R172 AI 工具：settings_update 支持 reg_ind_fields。"""
    from server.ai import tools as ai_tools
    conn = db_module.get_db()
    out = ai_tools.dispatch_tool("settings_update", {"reg_ind_fields": {"gender": "hidden", "unit": "hidden"}},
                                 comp_id=env["cid"], actor="测试")
    assert out.get("ok") is True, out
    assert out["data"]["reg_ind_fields"] == {"gender": "hidden", "unit": "hidden"}, out
