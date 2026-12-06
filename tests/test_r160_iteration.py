#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""R160 检录/主持台动线迭代回归：
- /api/events/{cid}/staff-events/{ceid} 单场条目快照（SSE 原位刷新的数据源）：
  完成场带 results/names/summary，进行中场带 roster/checked_n，鉴权与越权校验；
- 报名总表导入自动推断参赛形式（有搭档→双人 / T 编号与集体关键词→集体 / 其余→单人；
  只补空缺，不覆盖手动设置）。
"""
import os
import sys
import tempfile

if "server.app" not in sys.modules:
    _TMP = tempfile.mkdtemp(prefix="dsh-r160-")
    os.environ["DSPORT_DB"] = os.path.join(_TMP, "test.db")
    os.environ["DSPORT_FILES_DIR"] = os.path.join(_TMP, "files")

import asyncio  # noqa: E402
import httpx  # noqa: E402
import pytest  # noqa: E402

from server import app as app_module, db as db_module  # noqa: E402

db_module.init_db()

_SESSIONS = {}


def req(method, path, json=None, role=None, raw=None):
    headers = {}
    token = _SESSIONS.get(role)
    if token:
        headers["Cookie"] = "session=" + token
    content = None
    kw = {}
    if raw is not None:
        content = raw
        headers["Content-Type"] = "text/csv; charset=utf-8"
    elif json is not None:
        kw["json"] = json

    async def _run():
        transport = httpx.ASGITransport(app=app_module.app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as c:
            return await c.request(method, path, content=content, headers=headers, **kw)

    return asyncio.run(_run())


def _login(slot, payload):
    r = req("POST", "/api/login", json=payload)
    assert r.status_code == 200, r.text
    _SESSIONS[slot] = r.headers["set-cookie"].split("session=")[1].split(";")[0]


@pytest.fixture(scope="module", autouse=True)
def env():
    _login("admin", {"role": "admin", "password": "admin123"})
    return {}


def _mkcomp(name):
    cid = req("POST", "/api/events", json={"name": name}, role="admin").json()["id"]
    req("POST", "/api/events/%d/activate" % cid, json={}, role="admin")
    rows = ["项目编号,项目名称,背番号,选手姓名,选手身份,选手单位,搭档姓名,搭档身份,搭档单位"]
    rows.append("P1,华尔兹双项,%d,选手%d,新生,甲校,舞伴%d,新生,甲校" % (101, 1, 1))
    rows.append("P1,华尔兹双项,%d,选手%d,新生,甲校,舞伴%d,新生,甲校" % (102, 2, 2))
    rows.append("P2,队列舞公开组,T01,明星队列舞队,,甲校,,,")
    rows.append("P3,师生集体舞,%d,团结队,,乙校,,," % 201)
    rows.append("P4,新生华尔兹单项,%d,新生%d,新生,丙校,,," % (301, 3))
    req("POST", "/api/events/%d/imports/competitors" % cid, raw=("\n".join(rows) + "\n").encode("utf-8"), role="admin")
    req("POST", "/api/events/%d/imports/judges" % cid,
        raw="姓名,单位\n甲裁\n乙裁\n丙裁\n".encode("utf-8"), role="admin")
    sched = ("场次编号,场次名称,项目编号,轮次,舞种,评分类型,晋级人数,参赛选手\n"
             "S1,华尔兹决赛,P1,1,华尔兹,SKATING,0,\"101,102\"\n")
    req("POST", "/api/events/%d/imports/schedule" % cid, raw=sched.encode("utf-8"), role="admin")
    return cid


def test_import_pform_inference(env):
    """导入推断形式：搭档→双人、T 编号/集体关键词→集体、其余→单人。"""
    cid = _mkcomp("R160形式推断赛")
    forms = {r["code"]: r["pform"] for r in db_module.rows(db_module.get_db().execute(
        "SELECT code, pform FROM projects WHERE competition_id=?", (cid,)))}
    assert forms["P1"] == "double", forms
    assert forms["P2"] == "group", forms      # T 编号
    assert forms["P3"] == "group", forms      # 名称含「集体舞」
    assert forms["P4"] == "single", forms

    # 手动设置过的形式不被后续导入覆盖（只补空缺）
    conn = db_module.get_db()
    conn.execute("UPDATE projects SET pform='group' WHERE competition_id=? AND code='P4'", (cid,))
    conn.commit()
    rows = ["项目编号,项目名称,背番号,选手姓名,选手身份,选手单位,搭档姓名,搭档身份,搭档单位",
            "P4,新生华尔兹单项,301,新生3,新生,丙校,,,"]
    r = req("POST", "/api/events/%d/imports/competitors" % cid, raw=("\n".join(rows) + "\n").encode("utf-8"), role="admin")
    assert r.status_code == 200, r.text
    forms2 = {r0["code"]: r0["pform"] for r0 in db_module.rows(db_module.get_db().execute(
        "SELECT code, pform FROM projects WHERE competition_id=?", (cid,)))}
    assert forms2["P4"] == "group", "手动设置不应被导入覆盖: %s" % forms2


def test_staff_event_api(env):
    """单场条目快照：完成场带 results/names/summary；鉴权（未登录 401、跨赛事 400/404）。"""
    cid = _mkcomp("R160条目快照赛")
    ceid = next(e["id"] for e in req("GET", "/api/public/events/%d/schedule" % cid).json()["events"])
    # 开场 + 全检录 + 三裁顺位 → 收齐自动算
    nums = req("GET", "/api/competition-events/%d/progress" % ceid, role="admin").json()["roster"]
    assert req("POST", "/api/competition-events/%d/open" % ceid, json={"roster": nums}, role="admin").status_code == 200
    assert req("POST", "/api/competition-events/%d/checkin" % ceid, json={"numbers": nums, "state": True}, role="admin").status_code == 200
    for j in ("J1", "J2", "J3"):
        _login(j, {"role": "judge", "judge_id": j})
        r = req("PUT", "/api/judge/competition-events/%d/dances/%s/sheet" % (ceid, "华尔兹"),
                json={"values": {nums[0]: 1, nums[1]: 2}}, role=j)
        assert r.status_code == 200, r.text
    ev = db_module.rowdict(db_module.get_db().execute("SELECT status FROM events WHERE id=?", (ceid,)).fetchone())
    assert ev["status"] == "calculated", "三裁收齐应自动算分"

    # 检录员会话取条目快照
    r = req("POST", "/api/users", json={"username": "r160-marshal", "display_name": "检录员",
                                        "role": "marshal", "password": "r160marshal"}, role="admin")
    assert r.status_code == 200, r.text
    _login("r160-marshal", {"role": "marshal", "username": "r160-marshal", "password": "r160marshal", "competition_id": cid})
    r = req("GET", "/api/events/%d/staff-events/%d" % (cid, ceid), role="r160-marshal")
    assert r.status_code == 200, r.text
    it = r.json()["item"]
    assert it["id"] == ceid and it["is_done"] and it["status"] == "calculated"
    assert it["results"] and it["results"][0]["rank"] == 1
    names = it["names"]
    assert any("/" in v for v in names.values()), "双人项目姓名应为「选手 / 搭档」口径: %s" % names
    assert it["summary"].startswith("第1名 "), it["summary"]
    assert it["is_final"] is True and it["adv"] == 0

    # 未登录 → 401
    token = _SESSIONS.pop("r160-marshal")
    assert req("GET", "/api/events/%d/staff-events/%d" % (cid, ceid)).status_code == 401
    _SESSIONS["r160-marshal"] = token
    # 跨赛事场次 → 400
    cid2 = _mkcomp("R160条目快照赛B")
    assert req("GET", "/api/events/%d/staff-events/%d" % (cid2, ceid), role="r160-marshal").status_code == 400

    # 进行中场：roster/checked_n/total，无 results
    ceid2 = next(e["id"] for e in req("GET", "/api/public/events/%d/schedule" % cid2).json()["events"])
    it2 = req("GET", "/api/events/%d/staff-events/%d" % (cid2, ceid2), role="admin").json()["item"]
    assert not it2.get("is_done") and it2["total"] == 2 and it2["checked_n"] == 0
    assert "results" not in it2
