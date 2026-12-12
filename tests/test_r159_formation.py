#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""R159 队列舞回归：队员名单随报名填报 → 编入关联到队伍（competitor）→ 证书自动带出全部参赛舞者 → 评分制计名次。"""
import json
import os
import sys
import tempfile

if "server.app" not in sys.modules:
    _TMP = tempfile.mkdtemp(prefix="dsh-r159-")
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


def _mkcomp(name="R159队列舞赛"):
    cid = req("POST", "/api/events", json={"name": name}, role="admin").json()["id"]
    req("POST", "/api/events/%d/activate" % cid, json={}, role="admin")
    req("POST", "/api/events/%d/projects" % cid,
        json={"name": "队列舞公开组", "pform": "group", "dances": ["队列舞"], "phone": "13896201216"}, role="admin")
    req("POST", "/api/events/%d/registrations/settings" % cid,
        json={"reg_open": True, "reg_modes": ["individual", "unit"], "reg_note": "",
              "reg_unit_code": "", "max_projects": 0, "max_unit_entries": 0}, role="admin")
    return cid


def test_migration_tables(env):
    cols = {r[1] for r in db_module.get_db().execute("PRAGMA table_info(registrations)")}
    assert "team_members" in cols
    tcols = {r[1] for r in db_module.get_db().execute("PRAGMA table_info(team_members)")}
    assert {"competition_id", "competitor_id", "name", "ord"} <= tcols


def test_register_with_team_members(env):
    """队列舞报名：队员名单随条目存储；填了名单不告警，未填则提醒。"""
    cid = _mkcomp("R159报名赛")
    r = req("POST", "/api/public/events/%d/register" % cid,
            json={"mode": "individual", "contact_name": "领队甲", "contact_phone": "13700000001",
                  "members": [{"name": "校队列舞一队", "gender": "女",
                               "team_members": ["舞者甲", "舞者乙", "舞者丙", "舞者丁"],
                               "projects": ["1"], "phone": "13837473947"}]})
    assert r.status_code == 200, r.text
    assert not any("未填队员名单" in w for w in r.json()["warnings"])
    row = db_module.rowdict(db_module.get_db().execute(
        "SELECT name, team_members FROM registrations WHERE competition_id=?", (cid,)).fetchone())
    assert row["name"] == "校队列舞一队"
    assert json.loads(row["team_members"]) == ["舞者甲", "舞者乙", "舞者丙", "舞者丁"]
    # 未填队员名单 → 提醒
    r2 = req("POST", "/api/public/events/%d/register" % cid,
             json={"mode": "individual", "contact_name": "领队乙", "contact_phone": "13700000002",
                   "members": [{"name": "校队列舞二队", "gender": "女", "projects": ["1"], "phone": "13831778909"}]})
    assert r2.status_code == 200
    assert any("未填队员名单" in w for w in r2.json()["warnings"])


def test_convert_links_members(env):
    """编入名单：队伍 → competitors 行；队员逐人写入 team_members 并关联 competitor.id。"""
    cid = _mkcomp("R159编入赛")
    req("POST", "/api/public/events/%d/register" % cid,
        json={"mode": "individual", "contact_name": "领队", "contact_phone": "13700000003",
              "members": [{"name": "星河队列舞队", "gender": "女",
                           "team_members": ["李一", "王二", "赵三"], "projects": ["1"], "phone": "13899081613"}]})
    rows = db_module.rows(db_module.get_db().execute(
        "SELECT id FROM registrations WHERE competition_id=?", (cid,)))
    req("POST", "/api/events/%d/registrations/review" % cid,
        json={"ids": [r["id"] for r in rows], "action": "approve", "review_note": ""}, role="admin")
    r = req("POST", "/api/events/%d/registrations/convert" % cid, json={}, role="admin")
    assert r.status_code == 200, r.text
    comp = db_module.rowdict(db_module.get_db().execute(
        "SELECT id, number, name FROM competitors WHERE competition_id=?", (cid,)).fetchone())
    assert comp["name"] == "星河队列舞队"
    members = [r["name"] for r in db_module.rows(db_module.get_db().execute(
        "SELECT name FROM team_members WHERE competitor_id=? ORDER BY ord", (comp["id"],)))]
    assert members == ["李一", "王二", "赵三"]


def test_cert_auto_and_scoring_rank(env):
    """队列舞全链路：评分制按分计名次；证书候选含全部参赛队伍且队员名单自动带出。"""
    cid = _mkcomp("R159评分赛")
    # 两支队伍报名 → 审核 → 编入
    for i, (team, members) in enumerate([("甲校队列舞队", ["甲一", "甲二", "甲三", "甲四", "甲五", "甲六"]),
                                         ("乙校队列舞队", ["乙一", "乙二", "乙三", "乙四", "乙五", "乙六"])]):
        req("POST", "/api/public/events/%d/register" % cid,
            json={"mode": "individual", "contact_name": "领队%d" % i,
                  "contact_phone": "1370000010%d" % i,
                  "members": [{"name": team, "gender": "女", "phone": "1370000011%d" % i,
                               "team_members": members, "projects": ["1"]}]})
    rows = db_module.rows(db_module.get_db().execute(
        "SELECT id FROM registrations WHERE competition_id=?", (cid,)))
    req("POST", "/api/events/%d/registrations/review" % cid,
        json={"ids": [r["id"] for r in rows], "action": "approve", "review_note": ""}, role="admin")
    req("POST", "/api/events/%d/registrations/convert" % cid, json={}, role="admin")
    # 自动生成赛程（R158：集体项目默认评分制）→ 开场
    conn = db_module.get_db()
    assert app_module._auto_schedule(conn, cid, replace=True) == 1
    conn.commit()
    ev = db_module.rowdict(conn.execute(
        "SELECT id, scoring_type FROM events WHERE competition_id=?", (cid,)).fetchone())
    assert ev["scoring_type"] == "评分制"
    nums = sorted(r["number"] for r in db_module.rows(conn.execute(
        "SELECT number FROM competitors WHERE competition_id=?", (cid,))))
    assert req("POST", "/api/competition-events/%d/open" % ev["id"],
               json={"roster": nums}, role="admin").status_code == 200
    p = req("GET", "/api/competition-events/%d/progress" % ev["id"], role="admin").json()
    assert req("POST", "/api/competition-events/%d/checkin" % ev["id"],
               json={"numbers": p["roster"], "state": True}, role="admin").status_code == 200
    # 三裁按评分制打分（甲校总分高 → 第 1）；末裁收齐自动算分
    req("POST", "/api/events/%d/imports/judges" % cid,
        content="裁判ID,姓名\nJ1,甲裁\nJ2,乙裁\nJ3,丙裁\n".encode("utf-8"), role="admin")
    for slot in ("J1", "J2", "J3"):
        _login(slot, {"role": "judge", "judge_id": slot})
        values = {nums[0]: 9.5, nums[1]: 8.0}
        r = req("PUT", "/api/judge/competition-events/%d/dances/%s/sheet" % (ev["id"], "队列舞"),
                json={"values": values}, role=slot)
        assert r.status_code == 200, r.text
        if slot == "J3":
            assert r.json().get("auto_calculated") is True
    res = app_module.load_results(ev["id"])
    over = res["overall_results"]
    assert len(over) == 2 and over[0]["rank"] == 1
    # 发布 → 证书候选：全部参赛队伍 + 队员名单自动带出（无需手动录入）
    assert req("POST", "/api/competition-events/%d/publish" % ev["id"], json={}, role="admin").status_code == 200
    data = json.loads(req("GET", "/api/events/%d/certs/%d" % (cid, ev["id"]), role="admin").text)
    assert [x["rank"] for x in data["ranks"]] == [1, 2]
    by_num = {x["number"]: x["names"] for x in data["ranks"]}
    assert by_num[nums[0]][:1] == ["甲校队列舞队"] and set(by_num[nums[0]]) >= {"甲一", "甲六"}
    assert by_num[nums[1]][:1] == ["乙校队列舞队"] and set(by_num[nums[1]]) >= {"乙三"}
