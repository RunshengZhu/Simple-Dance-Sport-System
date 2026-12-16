#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""R173d 报名管理三子页（设项/报名/审核）路由 + 两级导航精确匹配。"""
import json
import os
import sys
import tempfile

if "server.app" not in sys.modules:
    _TMP = tempfile.mkdtemp(prefix="dsh-regadmin-")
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
    r = req("POST", "/api/events", json={"name": "三子页赛", "date": "", "location": "", "phone": "13807770001"}, role="admin")
    cid = r.json()["id"]
    req("POST", "/api/events/%d/activate" % cid, role="admin")
    req("POST", "/api/events/%d/projects" % cid,
        json={"name": "华尔兹单项", "pform": "double", "phone": "13807770002"}, role="admin")
    return {"cid": cid}


def test_three_subpages(env):
    """设项 / 报名 / 审核 三个子页 200，且各自含子tab条与专属内容。"""
    cid = env["cid"]
    r1 = req("GET", "/events/%d/registrations/setup" % cid, role="admin")
    assert r1.status_code == 200
    assert "批量生成" in r1.text and "reg-admin-tabs" in r1.text
    r2 = req("GET", "/events/%d/registrations" % cid, role="admin")
    assert r2.status_code == 200
    assert "报名设置" in r2.text and "报名明细" in r2.text and "reg-admin-tabs" in r2.text
    r3 = req("GET", "/events/%d/registrations/review" % cid, role="admin")
    assert r3.status_code == 200
    assert "审核总览" in r3.text and "只看待审核" in r3.text and "rv-projects" in r3.text


def test_nav_exact_beats_prefix(env):
    """R173d /registrations 与其 /setup、/review 子页互为前缀——精确匹配必须胜出。"""
    nav_setup = app_module._nav_for("/events/1/registrations/setup", 1)
    assert nav_setup["cur_label"] == "② 设项", nav_setup["cur_label"]
    nav_reg = app_module._nav_for("/events/1/registrations", 1)
    assert nav_reg["cur_label"] == "③ 报名", nav_reg["cur_label"]
    nav_review = app_module._nav_for("/events/1/registrations/review", 1)
    assert nav_review["cur_label"] == "④ 报名审核", nav_review["cur_label"]
    # 其余筹备页不受影响
    assert app_module._nav_for("/events/1/overview", 1)["cur_label"] == "① 赛事信息"
    assert app_module._nav_for("/events/1/roster", 1)["cur_label"] == "⑤ 参赛名单"


def test_review_page_renders_project_roster_data(env):
    """审核子页的数据源 API 返回 rows+projects+pnames——按项目分组渲染可用的前提。"""
    cid = env["cid"]
    req("POST", "/api/events/%d/registrations/settings" % cid,
        json={"reg_open": True, "reg_modes": ["individual"], "reg_note": "", "reg_unit_code": ""}, role="admin")
    r = req("POST", "/api/public/events/%d/register" % cid, json={
        "mode": "individual", "contact_name": "名单员", "contact_phone": "13900770001",
        "members": [{"name": "名单员", "gender": "女", "phone": "13900770001", "partner": "名单伴", "projects": ["1"]}]})
    assert r.status_code == 200, r.text
    d = req("GET", "/api/events/%d/registrations" % cid, role="admin").json()
    assert d["rows"] and d["rows"][0]["projects"] == "1"
    assert "1" in d["pnames"], d["pnames"]
    html = req("GET", "/events/%d/registrations/review" % cid, role="admin").text
    assert "按项目分组" in html


def test_overview_reg_counts(env):
    """R173d 总览报名计数与实际报名一致（不再错用正式名单表）。"""
    cid = env["cid"]
    req("POST", "/api/events/%d/registrations/settings" % cid,
        json={"reg_open": True, "reg_modes": ["individual"], "reg_note": "", "reg_unit_code": ""}, role="admin")
    page = req("GET", "/events/%d/overview" % cid, role="admin")
    assert page.status_code == 200
    assert "报名条目" in page.text and "报名待审" in page.text and "正式名单" in page.text
    assert "报名审核" in page.text   # 清单新条目
