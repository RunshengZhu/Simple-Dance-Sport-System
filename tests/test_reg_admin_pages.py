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
    assert "rv-stats" in r3.text and "只看待审核" in r3.text and "rv-projects" in r3.text
    assert "总表（去重）" in r3.text and "rv-view-switch" in r3.text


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
    assert "总表（去重）" in html and "rv-view-switch" in html


def test_admin_update_registration_fields(env):
    """R173f 管理员就地修正基础信息：性别/单位/身份可改，非法性别被拒，改动进审计。"""
    cid = env["cid"]
    req("POST", "/api/events/%d/registrations/settings" % cid,
        json={"reg_open": True, "reg_modes": ["individual"], "reg_note": "", "reg_unit_code": "",
              "ind_fields": {"gender": "hidden", "unit": "hidden"}}, role="admin")
    r = req("POST", "/api/public/events/%d/register" % cid, json={
        "mode": "individual", "contact_name": "补录员", "contact_phone": "13900770002",
        "members": [{"name": "补录员", "phone": "13900770002", "projects": ["1"]}]})
    assert r.status_code == 200, r.text
    rid = db_module.rows(db_module.get_db().execute(
        "SELECT id FROM registrations WHERE name='补录员'"))[0]["id"]
    # 非法性别 400
    r = req("POST", "/api/events/%d/registrations/%d/update" % (cid, rid),
            json={"gender": "其他"}, role="admin")
    assert r.status_code == 400, r.text
    # 正常补录
    r = req("POST", "/api/events/%d/registrations/%d/update" % (cid, rid),
            json={"gender": "女", "unit_self": "北交大", "role": "新生"}, role="admin")
    assert r.status_code == 200, r.text
    row = db_module.rowdict(db_module.get_db().execute(
        "SELECT gender, unit_self, role, status FROM registrations WHERE id=?", (rid,)).fetchone())
    assert row["gender"] == "女" and row["unit_self"] == "北交大" and row["role"] == "新生", row
    assert row["status"] == "pending", "只改资料不动审核状态"
    # 审计留痕
    a = db_module.rows(db_module.get_db().execute(
        "SELECT action, detail FROM audit_log WHERE action='reg_edit' ORDER BY id DESC LIMIT 1"))[0]
    assert "性别=女" in a["detail"], a


def test_partner_gender_completion(env):
    """R173h 只作为舞伴被填报（无自己的行）：主报行 partner_gender 可由管理员补录。"""
    cid = env["cid"]
    req("POST", "/api/events/%d/registrations/settings" % cid,
        json={"reg_open": True, "reg_modes": ["individual"], "reg_note": "", "reg_unit_code": "",
              "ind_fields": {"gender": "required", "unit": "hidden"}}, role="admin")
    # 女选手填报男舞伴（舞伴未自行报名），表单选填舞伴性别
    r = req("POST", "/api/public/events/%d/register" % cid, json={
        "mode": "individual", "contact_name": "女伴主", "contact_phone": "13900770003",
        "members": [{"name": "女伴主", "gender": "女", "phone": "13900770003",
                     "partner": "被填报男伴", "partner_gender": "", "projects": ["1"]}]})
    assert r.status_code == 200, r.text
    rid = db_module.rows(db_module.get_db().execute(
        "SELECT id FROM registrations WHERE name='女伴主'"))[0]["id"]
    row = db_module.rowdict(db_module.get_db().execute(
        "SELECT partner, partner_gender FROM registrations WHERE id=?", (rid,)).fetchone())
    assert row["partner"] == "被填报男伴" and row["partner_gender"] == "", row
    # 管理员补录舞伴性别
    r = req("POST", "/api/events/%d/registrations/%d/update" % (cid, rid),
            json={"partner_gender": "男"}, role="admin")
    assert r.status_code == 200, r.text
    row = db_module.rowdict(db_module.get_db().execute(
        "SELECT partner_gender FROM registrations WHERE id=?", (rid,)).fetchone())
    assert row["partner_gender"] == "男", row


def test_edit_syncs_across_same_athlete(env):
    """R173i 编辑同步：同选手多条目——本人字段全同步；舞伴字段只同步同舞伴条目。"""
    cid = env["cid"]
    req("POST", "/api/events/%d/registrations/settings" % cid,
        json={"reg_open": True, "reg_modes": ["individual"], "reg_note": "", "reg_unit_code": "",
              "ind_fields": {"gender": "hidden", "unit": "hidden"}}, role="admin")
    req("POST", "/api/events/%d/projects" % cid,
        json={"name": "单人同步R173i", "pform": "single", "phone": "13807770003"}, role="admin")
    _submit_reg(cid, "同步员", "13900770004", "同步伴", ["1", "2"])
    conn = db_module.get_db()
    rows = {r["projects"]: r["id"] for r in db_module.rows(conn.execute(
        "SELECT id, projects FROM registrations WHERE name='同步员'"))}
    assert set(rows) == {"1", "2"}, rows
    # 编辑双人行（项目1）的性别与舞伴性别
    r = req("POST", "/api/events/%d/registrations/%d/update" % (cid, rows["1"]),
            json={"gender": "男", "unit_self": "同步大学", "partner_gender": "女"}, role="admin")
    assert r.status_code == 200, r.text
    assert r.json()["synced"] == 2, r.json()
    rs = {x["projects"]: x for x in db_module.rows(conn.execute(
        "SELECT projects, gender, unit_self, partner, partner_gender FROM registrations WHERE name='同步员'"))}
    # 本人字段同步到全部条目
    assert rs["2"]["gender"] == "男" and rs["2"]["unit_self"] == "同步大学", rs
    # 舞伴性别不同步到不同舞伴（单人行无舞伴）
    assert rs["2"]["partner_gender"] == "", rs
    assert rs["1"]["partner_gender"] == "女", rs


def _submit_reg(cid, name, phone, partner, projects):
    r = req("POST", "/api/public/events/%d/register" % cid, json={
        "mode": "individual", "contact_name": name, "contact_phone": phone,
        "members": [{"name": name, "phone": phone, "partner": partner, "projects": projects}]})
    assert r.status_code == 200, r.text


def test_review_approve_auto_syncs_roster(env):
    """R174e 审核通过即自动编入：响应带回编入摘要，参赛名单即时同步。"""
    cid = env["cid"]
    req("POST", "/api/events/%d/registrations/settings" % cid,
        json={"reg_open": True, "reg_modes": ["individual"], "reg_note": "", "reg_unit_code": ""}, role="admin")
    r = req("POST", "/api/public/events/%d/register" % cid, json={
        "mode": "individual", "contact_name": "自同选手", "contact_phone": "13900770005",
        "members": [{"name": "自同选手", "gender": "男", "phone": "13900770005",
                     "partner": "自动伴", "projects": ["1"]}]})
    assert r.status_code == 200, r.text
    rid = db_module.rows(db_module.get_db().execute(
        "SELECT id FROM registrations WHERE name='自同选手'"))[0]["id"]
    r = req("POST", "/api/events/%d/registrations/review" % cid,
            json={"ids": [rid], "action": "approve"}, role="admin")
    assert r.status_code == 200, r.text
    conv = r.json().get("convert")
    assert conv and conv["rows"] >= 1, r.json()
    comp = db_module.rows(db_module.get_db().execute(
        "SELECT name, partner FROM competitors WHERE competition_id=? AND name='自同选手'", (cid,)))
    assert comp and comp[0]["partner"] == "自动伴", comp
    # 通过后 approved 清零 → roster 页无待编入提示条
    page = req("GET", "/events/%d/roster" % cid, role="admin")
    assert page.status_code == 200 and "尚未编入本名单" not in page.text


def test_admin_add_registration(env):
    """R174c 管理员代报：新增即已通过 + 自动编入名单；双人必填舞伴。"""
    cid = env["cid"]
    # 双人项目缺舞伴 → 400
    r = req("POST", "/api/events/%d/registrations/add" % cid,
            json={"name": "代报员", "gender": "女", "projects": ["1"]}, role="admin")
    assert r.status_code == 400, r.text
    r = req("POST", "/api/events/%d/registrations/add" % cid,
            json={"name": "代报员", "gender": "女", "phone": "13900770006",
                  "partner": "代报伴", "partner_gender": "男", "projects": ["1"]}, role="admin")
    assert r.status_code == 200, r.text
    rows = db_module.rows(db_module.get_db().execute(
        "SELECT status, note, partner FROM registrations WHERE name='代报员'"))
    assert rows and all(x["status"] == "imported" and "管理员新增" in (x["note"] or "") for x in rows), rows
    comp = db_module.rows(db_module.get_db().execute(
        "SELECT partner FROM competitors WHERE competition_id=? AND name='代报员'", (cid,)))
    assert comp and comp[0]["partner"] == "代报伴", comp
    a = db_module.rows(db_module.get_db().execute(
        "SELECT action FROM audit_log WHERE action='reg_add' ORDER BY id DESC LIMIT 1"))[0]
    assert a["action"] == "reg_add"


def test_admin_delete_registration(env):
    """R174c 删除报名条目：已编入的联动移除名单行；不存在的 404。"""
    cid = env["cid"]
    r = req("POST", "/api/events/%d/registrations/add" % cid,
            json={"name": "删除员", "gender": "男", "phone": "13900770007",
                  "partner": "删除伴", "projects": ["1"]}, role="admin")
    assert r.status_code == 200, r.text
    rid = db_module.rows(db_module.get_db().execute(
        "SELECT id FROM registrations WHERE name='删除员'"))[0]["id"]
    assert db_module.rows(db_module.get_db().execute(
        "SELECT id FROM competitors WHERE competition_id=? AND name='删除员'", (cid,)))
    r = req("POST", "/api/events/%d/registrations/%d/delete" % (cid, rid), role="admin")
    assert r.status_code == 200, r.text
    assert not db_module.rows(db_module.get_db().execute(
        "SELECT id FROM registrations WHERE id=?", (rid,)))
    assert not db_module.rows(db_module.get_db().execute(
        "SELECT id FROM competitors WHERE competition_id=? AND name='删除员'", (cid,)))
    r = req("POST", "/api/events/%d/registrations/%d/delete" % (cid, rid), role="admin")
    assert r.status_code == 404, r.text


def test_roster_pdf_export(env):
    """R174k 参赛名单 PDF 导出：按项目分组的名单 PDF（审核通过自动编入后的名单）。"""
    cid = env["cid"]
    r = req("GET", "/api/events/%d/exports/roster?format=pdf" % cid, role="admin")
    assert r.status_code == 200, r.status_code
    assert r.headers["content-type"].startswith("application/pdf"), r.headers
    assert r.content[:4] == b"%PDF", r.content[:8]
    assert len(r.content) > 1000, len(r.content)


def test_runsheet_pdf_export(env):
    """R174m 赛程总表 PDF（含选手）：按出场顺序逐场列选手，休息标记场为分隔行。"""
    cid = env["cid"]
    r = req("GET", "/api/public/events/%d/exports/runsheet?format=pdf" % cid)
    assert r.status_code == 200, r.status_code
    assert r.content[:4] == b"%PDF", r.content[:8]
    assert len(r.content) > 1000, len(r.content)


def test_overview_reg_counts(env):
    """R173d 总览报名计数与实际报名一致（不再错用正式名单表）。"""
    cid = env["cid"]
    req("POST", "/api/events/%d/registrations/settings" % cid,
        json={"reg_open": True, "reg_modes": ["individual"], "reg_note": "", "reg_unit_code": ""}, role="admin")
    page = req("GET", "/events/%d/overview" % cid, role="admin")
    assert page.status_code == 200
    assert "报名条目" in page.text and "报名待审" in page.text and "正式名单" in page.text
    assert "报名审核" in page.text   # 清单新条目
