#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""R158 遗留项回归：集体项目自动生成默认评分制 / 团体总分空单位归属 / 报名无单位前置警告。"""
import os
import sys
import tempfile

if "server.app" not in sys.modules:
    _TMP = tempfile.mkdtemp(prefix="dsh-r158-")
    os.environ["DSPORT_DB"] = os.path.join(_TMP, "test.db")
    os.environ["DSPORT_FILES_DIR"] = os.path.join(_TMP, "files")

import asyncio  # noqa: E402
import httpx  # noqa: E402
import pytest  # noqa: E402

from server import app as app_module, db as db_module  # noqa: E402

db_module.init_db()

_SESSIONS = {}


def req(method, path, json=None, role=None, content=None):
    headers = {}
    token = _SESSIONS.get(role)
    if token:
        headers["Cookie"] = "session=" + token

    async def _run():
        transport = httpx.ASGITransport(app=app_module.app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as c:
            return await c.request(method, path, json=json, content=content, headers=headers)

    return asyncio.run(_run())


def _login(slot, payload):
    r = req("POST", "/api/login", json=payload)
    assert r.status_code == 200, r.text
    _SESSIONS[slot] = r.headers["set-cookie"].split("session=")[1].split(";")[0]


@pytest.fixture(scope="module", autouse=True)
def env():
    _login("admin", {"role": "admin", "password": "admin123"})
    return {}


def test_auto_schedule_group_uses_score(env):
    """R158：集体项目（pform=group）自动生成应为评分制；单人/双人保持顺位法。"""
    cid = req("POST", "/api/events", json={"name": "R158自动赛", "phone": "13855259357"}, role="admin").json()["id"]
    req("POST", "/api/events/%d/activate" % cid, json={}, role="admin")
    conn = db_module.get_db()
    conn.execute("INSERT INTO projects(competition_id, code, name, pform) VALUES(?,?,?,?)",
                 (cid, "G1", "测试团体舞", "group"))
    conn.execute("INSERT INTO projects(competition_id, code, name, pform) VALUES(?,?,?,?)",
                 (cid, "D1", "单人华尔兹", "single"))
    for n in range(301, 310):   # 9 人 → 预赛+决赛
        conn.execute("INSERT INTO competitors(competition_id, number, name, unit, project_code) VALUES(?,?,?,?,?)",
                     (cid, str(n), "队%d" % n, "甲校", "G1"))
    for n in (401, 402):        # 2 人 → 单场决赛
        conn.execute("INSERT INTO competitors(competition_id, number, name, unit, project_code) VALUES(?,?,?,?,?)",
                     (cid, str(n), "选%d" % n, "乙校", "D1"))
    conn.commit()
    created = app_module._auto_schedule(conn, cid, replace=False)
    assert created == 3   # G1 预赛+决赛 / D1 决赛
    styp = {r["code"]: r["scoring_type"] for r in db_module.rows(
        conn.execute("SELECT code, scoring_type FROM events WHERE competition_id=?", (cid,)))}
    assert styp["G1-R1"] == "评分制" and styp["G1-R2"] == "评分制"
    assert styp["D1-R1"] == "顺位法"
    # 集体项目晋级结构不变：预赛带全名单、决赛留空待回填
    adv = {r["code"]: r["advancement_count"] for r in db_module.rows(
        conn.execute("SELECT code, advancement_count FROM events WHERE competition_id=?", (cid,)))}
    assert adv["G1-R1"] == 8 and adv["G1-R2"] == 0


def test_register_no_unit_warning(env):
    """R158：个人报名未填单位 → 提交响应带团体分归属警告；填单位则无该警告。"""
    cid = req("POST", "/api/events", json={"name": "R158警告赛", "phone": "13853207961"}, role="admin").json()["id"]
    req("POST", "/api/events/%d/activate" % cid, json={}, role="admin")
    req("POST", "/api/events/%d/projects" % cid,
        json={"name": "警告单项", "pform": "single", "phone": "13853665599"}, role="admin")
    req("POST", "/api/events/%d/registrations/settings" % cid,
        json={"reg_open": True, "reg_modes": ["individual", "unit"], "reg_note": "",
              "reg_unit_code": "", "max_projects": 0, "max_unit_entries": 0}, role="admin")
    r = req("POST", "/api/public/events/%d/register" % cid,
            json={"mode": "individual", "contact_name": "无单位选手", "contact_phone": "13900000001",
                  "members": [{"name": "无单位选手", "gender": "女", "projects": ["1"], "phone": "13813937736"}]})
    assert r.status_code == 200, r.text
    warnings = r.json()["warnings"]
    assert any("无法计入团体总分" in w and "无单位选手" in w for w in warnings), warnings
    r2 = req("POST", "/api/public/events/%d/register" % cid,
             json={"mode": "individual", "contact_name": "有单位选手", "contact_phone": "13900000002",
                   "members": [{"name": "有单位选手", "gender": "女", "unit": "丙校", "projects": ["1"], "phone": "13885764125"}]})
    assert r2.status_code == 200
    assert not any("无法计入团体总分" in w for w in r2.json()["warnings"])


def test_register_unit_hidden_no_warning(env):
    """R173：单位不收集（hidden）的赛事——未填单位不再提示团体分归属警告。"""
    cid = req("POST", "/api/events", json={"name": "R173无单位赛", "phone": "13853207962"}, role="admin").json()["id"]
    req("POST", "/api/events/%d/activate" % cid, json={}, role="admin")
    req("POST", "/api/events/%d/projects" % cid,
        json={"name": "无单位单项", "pform": "single", "phone": "13853665600"}, role="admin")
    req("POST", "/api/events/%d/registrations/settings" % cid,
        json={"reg_open": True, "reg_modes": ["individual"], "reg_note": "",
              "reg_unit_code": "", "ind_fields": {"gender": "hidden", "unit": "hidden"}}, role="admin")
    r = req("POST", "/api/public/events/%d/register" % cid,
            json={"mode": "individual", "contact_name": "隐单位选手", "contact_phone": "13900000003",
                  "members": [{"name": "隐单位选手", "projects": ["1"], "phone": "13900000003"}]})
    assert r.status_code == 200, r.text
    warnings = r.json()["warnings"]
    assert not any("单位" in w for w in warnings), warnings


def test_team_entries_skips_unitless(env, monkeypatch):
    """R158：双方均无单位的组合不再产生 unit='' 的团体分；主报单位缺失时归搭档单位。"""
    cid = req("POST", "/api/events", json={"name": "R158归属赛", "phone": "13825541694"}, role="admin").json()["id"]
    conn = db_module.get_db()
    conn.execute(
        "INSERT INTO events(competition_id, code, name, project_code, round, scoring_type, status, published, team_mode) "
        "VALUES(?,?,?,?,?,?,?,?, 'standard')",
        (cid, "X-R1", "归属决赛", "X", 1, "顺位法", "published", 1))
    # 301：主报+舞伴均无单位；302：主报无单位、舞伴有单位；303：正常有单位
    conn.execute("INSERT INTO competitors(competition_id, number, name, unit, partner_unit, project_code) "
                 "VALUES(?,?,?,?,?,?)", (cid, "301", "双双无", "", "", "X"))
    conn.execute("INSERT INTO competitors(competition_id, number, name, unit, partner_unit, project_code) "
                 "VALUES(?,?,?,?,?,?)", (cid, "302", "主无伴有", "", "丁校", "X"))
    conn.execute("INSERT INTO competitors(competition_id, number, name, unit, partner_unit, project_code) "
                 "VALUES(?,?,?,?,?,?)", (cid, "303", "正常", "丙校", "", "X"))
    conn.commit()
    monkeypatch.setattr(app_module, "load_results", lambda ceid: {"overall_results": [
        {"competitor_number": "301", "rank": 1},
        {"competitor_number": "302", "rank": 2},
        {"competitor_number": "303", "rank": 3}]})
    entries = app_module._team_entries(cid, published_only=False)
    by_num = {}
    for e in entries:
        by_num.setdefault(e["number"], []).append(e["unit"])
    assert "301" not in by_num, "双方无单位组合不应计入团体分"
    assert sorted(by_num.get("302", [])) == ["丁校"], "主报单位缺失应整份归搭档单位"
    assert by_num.get("303") == ["丙校"]
    assert all(e["unit"] for e in entries), "不应出现空单位条目"


def test_import_accepts_hao_alias(env):
    """R158：自填 CSV 的「背号」列名与模板的「背番号」等效。"""
    cid = req("POST", "/api/events", json={"name": "R158别名赛", "phone": "13899773907"}, role="admin").json()["id"]
    csv_body = "背号,姓名,学校/单位,项目编号\n501,别名选手,戊校,XM\n".encode("utf-8")
    r = req("POST", "/api/events/%d/imports/competitors" % cid, content=csv_body, role="admin")
    assert r.status_code == 200 and r.json()["imported"] == 1, r.text
    row = db_module.rowdict(db_module.get_db().execute(
        "SELECT number, name FROM competitors WHERE competition_id=?", (cid,)).fetchone())
    assert row["number"] == "501" and row["name"] == "别名选手"
