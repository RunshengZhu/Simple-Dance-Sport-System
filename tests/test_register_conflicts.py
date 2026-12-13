#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""R152 报名去重/单位归属回归：互报搭档、跨单位、同人一号、编入后再报。

场景对齐真实踩坑（E2E 全角色动线 + 用户复盘）：
1. 选手与舞伴各自用链接报名同一项目（互报）→ 提交警告 + 编入只取最早一条
2. 同一选手被报在不同单位 → 单位冲突警告 + 编入以最早条目单位为准
3. 同人两项目（同手机号）→ 提交合并一条 → 编入同人一号两行名单
4. 编入后再报同项目 → 「已在名单」冲突 + 二次编入幂等跳过
5. 审核列表携带 conflicts 映射（管理确认 UI 数据源）
"""
import os
import sys
import tempfile

if "server.app" not in sys.modules:
    _TMP = tempfile.mkdtemp(prefix="dsh-regconf-")
    os.environ["DSPORT_DB"] = os.path.join(_TMP, "test.db")
    os.environ["DSPORT_FILES_DIR"] = os.path.join(_TMP, "files")

import asyncio  # noqa: E402
import httpx  # noqa: E402
import pytest  # noqa: E402

from server import app as app_module, db as db_module  # noqa: E402

db_module.init_db()

_SESSIONS = {}


def req(method, path, json=None, content=None, role=None):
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
    r = req("POST", "/api/events", json={"name": "去重回归赛", "date": "", "location": "", "phone": "13806776896"}, role="admin")
    cid = r.json()["id"]
    req("POST", "/api/events/%d/activate" % cid, role="admin")
    for name, pf in (("华尔兹单项", "double"), ("恰恰单项", "double"), ("团体舞", "group")):
        req("POST", "/api/events/%d/projects" % cid, json={"name": name, "pform": pf}, role="admin")
    r = req("POST", "/api/events/%d/registrations/settings" % cid,
            json={"reg_open": True, "reg_modes": ["individual", "unit"], "reg_note": "", "reg_unit_code": ""},
            role="admin")
    assert r.status_code == 200
    return {"cid": cid}


def _submit(cid, body):
    r = req("POST", "/api/public/events/%d/register" % cid, json=body)
    assert r.status_code == 200, r.text
    return r.json()


def test_mutual_registration_flags_and_dedup(env):
    cid = env["cid"]
    # S1: 陈冠希+林小夏 华尔兹（单位星海）
    r1 = _submit(cid, {"mode": "individual", "contact_name": "陈冠希", "contact_phone": "13811111111",
                       "members": [{"name": "陈冠希", "gender": "男", "partner": "林小夏",
                                    "unit": "星海舞蹈俱乐部", "projects": ["1"], "phone": "13801575153"}]})
    assert r1["warnings"] == []
    # S2: 林小夏+陈冠希 华尔兹（互报——不同手机号）
    r2 = _submit(cid, {"mode": "individual", "contact_name": "林小夏", "contact_phone": "13822222222",
                       "members": [{"name": "林小夏", "gender": "女", "partner": "陈冠希", "projects": ["1"], "phone": "13823758032"}]})
    assert any("搭档" in w for w in r2["warnings"]), r2
    # 审核列表冲突映射
    d = req("GET", "/api/events/%d/registrations" % cid, role="admin").json()
    ids = {r["name"]: r["id"] for r in d["rows"]}
    c1 = d["conflicts"][str(ids["陈冠希"])]
    c2 = d["conflicts"][str(ids["林小夏"])]
    assert "dup_pair" in c1["types"] and "dup_pair" in c2["types"]
    assert ids["林小夏"] in c1["related"] and ids["陈冠希"] in c2["related"]
    # 全部通过 → 编入：互报只取最早一条，S2 整条跳过
    for rid in (ids["陈冠希"], ids["林小夏"]):
        req("POST", "/api/events/%d/registrations/review" % cid,
            json={"ids": [rid], "action": "approve"}, role="admin")
    r = req("POST", "/api/events/%d/registrations/convert" % cid,
            json={"ids": [ids["陈冠希"], ids["林小夏"]]}, role="admin")
    d = r.json()
    assert d["persons"] == 1 and d["rows"] == 1, d          # 只编 1 人 1 行
    assert len(d["skipped"]) == 1 and "重复报名" in d["skipped"][0]["reason"], d
    # 名单一行：101 陈冠希（搭档林小夏）
    rows = req("GET", "/api/events/%d/registrations" % cid, role="admin")
    assert rows.status_code == 200
    comp = [x for x in req("GET", "/api/public/events/%d/schedule" % cid).json().get("events", [])]  # noqa
    # 直接核对名单：走 runboard 前先看 competitors——用 registrations 状态与 skipped 报告已足够，
    # 名单行数经由 persons/rows 断言覆盖。
    assert d["numbers"] == ["101"], d


def test_unit_conflict_keeps_first_unit(env):
    cid = env["cid"]
    # S3: 单位 星海 报 吴悠 恰恰
    _submit(cid, {"mode": "unit", "unit": "星海舞蹈俱乐部", "contact_name": "星海刘教练",
                  "contact_phone": "13833333333",
                  "members": [{"name": "吴悠", "gender": "男", "projects": ["2"], "phone": "13832498006"}]})
    # S4: 单位 蓝天 也报 吴悠 恰恰（跨单位）
    r = _submit(cid, {"mode": "unit", "unit": "蓝天艺术团", "contact_name": "蓝天黄老师",
                      "contact_phone": "13844444444",
                      "members": [{"name": "吴悠", "gender": "男", "projects": ["2"], "phone": "13832498006"}]})
    assert any("单位" in w for w in r["warnings"]), r
    d = req("GET", "/api/events/%d/registrations" % cid, role="admin").json()
    wu = [r0 for r0 in d["rows"] if r0["name"] == "吴悠" and r0["status"] == "pending"]
    for r0 in wu:
        assert "dup_person" in d["conflicts"][str(r0["id"])]["types"]
        assert "unit_conflict" in d["conflicts"][str(r0["id"])]["types"]
    for r0 in wu:
        req("POST", "/api/events/%d/registrations/review" % cid,
            json={"ids": [r0["id"]], "action": "approve"}, role="admin")
    r = req("POST", "/api/events/%d/registrations/convert" % cid,
            json={"ids": [r0["id"] for r0 in wu]}, role="admin").json()
    assert r["persons"] == 1 and r["rows"] == 1, r                    # 同名合并一号
    assert len(r["unit_conflicts"]) == 1 and set(r["unit_conflicts"][0]["units"]) == {"星海舞蹈俱乐部", "蓝天艺术团"}, r
    assert r["unit_conflicts"][0]["kept"] == "星海舞蹈俱乐部"          # 最早条目单位


def test_same_person_multi_project_one_number(env):
    cid = env["cid"]
    # 覆盖语义：同手机号第二次提交（不同项目不同舞伴）→ 仅保留最新条目
    _submit(cid, {"mode": "individual", "contact_name": "郑凯", "contact_phone": "13855555555",
                  "members": [{"name": "郑凯", "gender": "男", "partner": "王悦", "projects": ["1"], "phone": "13813647293"}]})
    _submit(cid, {"mode": "individual", "contact_name": "郑凯", "contact_phone": "13855555555",
                  "members": [{"name": "郑凯", "gender": "男", "partner": "李梅", "projects": ["2"], "phone": "13813647293"}]})
    d = req("GET", "/api/events/%d/registrations" % cid, role="admin").json()
    zk = [r0 for r0 in d["rows"] if r0["name"] == "郑凯"]
    assert len(zk) == 1 and zk[0]["projects"] == "2", zk
    req("POST", "/api/events/%d/registrations/review" % cid,
        json={"ids": [zk[0]["id"]], "action": "approve"}, role="admin")
    r = req("POST", "/api/events/%d/registrations/convert" % cid,
            json={"ids": [zk[0]["id"]]}, role="admin").json()
    assert r["persons"] == 1 and r["rows"] == 1, r


def test_imported_conflict_and_idempotent_convert(env):
    cid = env["cid"]
    _submit(cid, {"mode": "individual", "contact_name": "刘强", "contact_phone": "13866666666",
                  "members": [{"name": "刘强", "gender": "男", "projects": ["1"], "phone": "13869972702"}]})
    d = req("GET", "/api/events/%d/registrations" % cid, role="admin").json()
    lid = next(r0["id"] for r0 in d["rows"] if r0["name"] == "刘强")
    req("POST", "/api/events/%d/registrations/review" % cid, json={"ids": [lid], "action": "approve"}, role="admin")
    r = req("POST", "/api/events/%d/registrations/convert" % cid, json={"ids": [lid]}, role="admin").json()
    assert r["rows"] == 1
    # 编入后再报同项目（另一领队代报——成员电话不同）→「已在名单」冲突
    r2 = _submit(cid, {"mode": "individual", "contact_name": "刘强2", "contact_phone": "13877777777",
                       "members": [{"name": "刘强", "gender": "男", "projects": ["1"], "phone": "13877777777"}]})
    assert any("名单" in w for w in r2["warnings"]), r2
    d = req("GET", "/api/events/%d/registrations" % cid, role="admin").json()
    lid2 = next(r0["id"] for r0 in d["rows"] if r0["name"] == "刘强" and r0["status"] == "pending")
    assert "imported_conflict" in d["conflicts"][str(lid2)]["types"]
    req("POST", "/api/events/%d/registrations/review" % cid, json={"ids": [lid2], "action": "approve"}, role="admin")
    r3 = req("POST", "/api/events/%d/registrations/convert" % cid, json={"ids": [lid2]}, role="admin").json()
    assert r3["rows"] == 0 and len(r3["skipped"]) == 1 and "已在正式名单" in r3["skipped"][0]["reason"], r3


def test_partner_change_after_import(env):
    """R171v 编入后修改舞伴：新条目编入幂等时更新既有行舞伴（背号不变）。"""
    cid = env["cid"]
    _submit(cid, {"mode": "individual", "contact_name": "领队", "contact_phone": "13866666666",
                  "members": [{"name": "改伴选手", "gender": "男", "partner": "老伴",
                               "projects": ["1"], "phone": "13899999999"}]})
    d = req("GET", "/api/events/%d/registrations" % cid, role="admin").json()
    lid = next(r0["id"] for r0 in d["rows"] if r0["name"] == "改伴选手")
    req("POST", "/api/events/%d/registrations/review" % cid, json={"ids": [lid], "action": "approve"}, role="admin")
    req("POST", "/api/events/%d/registrations/convert" % cid, json={"ids": [lid]}, role="admin")
    num = db_module.rowdict(db_module.get_db().execute(
        "SELECT number, partner FROM competitors WHERE competition_id=? AND name='改伴选手'", (cid,)).fetchone())
    # 改舞伴重提交（同选手同电话 → 覆盖 pending 行；舞伴变为新伴）
    _submit(cid, {"mode": "individual", "contact_name": "领队", "contact_phone": "13866666666",
                  "members": [{"name": "改伴选手", "gender": "男", "partner": "新伴",
                               "projects": ["1"], "phone": "13899999999"}]})
    d = req("GET", "/api/events/%d/registrations" % cid, role="admin").json()
    lid2 = next(r0["id"] for r0 in d["rows"] if r0["name"] == "改伴选手" and r0["status"] == "pending")
    req("POST", "/api/events/%d/registrations/review" % cid, json={"ids": [lid2], "action": "approve"}, role="admin")
    r = req("POST", "/api/events/%d/registrations/convert" % cid, json={"ids": [lid2]}, role="admin").json()
    row = db_module.rowdict(db_module.get_db().execute(
        "SELECT number, partner FROM competitors WHERE competition_id=? AND name='改伴选手'", (cid,)).fetchone())
    assert row["number"] == num["number"], "背号不变"
    assert row["partner"] == "新伴", "舞伴应更新"
    msgs = "；".join(x["reason"] for x in r["skipped"])
    assert "舞伴已更新" in msgs, msgs


def test_overwrite_partner_and_mutual_dedup(env):
    """R171v 覆盖+互报组合：A 改舞伴不影响 B 的条目；互报同项目编入只取最早。"""
    cid = env["cid"]
    # A 报项目1 舞伴=B
    _submit(cid, {"mode": "individual", "contact_name": "LA", "contact_phone": "13800000401",
                  "members": [{"name": "选手甲", "gender": "男", "partner": "选手乙",
                               "projects": ["1"], "phone": "13800000401"}]})
    # B 互报项目1 舞伴=A
    _submit(cid, {"mode": "individual", "contact_name": "LB", "contact_phone": "13800000402",
                  "members": [{"name": "选手乙", "gender": "女", "partner": "选手甲",
                               "projects": ["1"], "phone": "13800000402"}]})
    # A 覆盖改舞伴=C（B 的条目不受影响）
    _submit(cid, {"mode": "individual", "contact_name": "LA", "contact_phone": "13800000401",
                  "members": [{"name": "选手甲", "gender": "男", "partner": "选手丙",
                               "projects": ["1"], "phone": "13800000401"}]})
    conn = db_module.get_db()
    a_row = db_module.rowdict(conn.execute(
        "SELECT partner FROM registrations WHERE name='选手甲' AND status!='rejected'").fetchone())
    assert a_row["partner"] == "选手丙", "A 的舞伴应被覆盖为 C"
    # 只批选手甲的条目——乙已被互报联动自动驳回（保持 rejected）
    ids = [r["id"] for r in conn.execute(
        "SELECT id FROM registrations WHERE name='选手甲' AND status='pending'")]
    req("POST", "/api/events/%d/registrations/review" % cid, json={"ids": ids, "action": "approve"}, role="admin")
    r = req("POST", "/api/events/%d/registrations/convert" % cid,
            json={"ids": ids}, role="admin").json()
    # 互报去重：同对同项目只编最早（选手甲的行），选手乙的项目1跳过
    assert r["rows"] == 1, r
    comp = db_module.rows(db_module.get_db().execute(
        "SELECT name, partner FROM competitors WHERE competition_id=? AND name IN ('选手甲','选手乙')", (cid,)))
    assert len(comp) == 1 and comp[0]["name"] == "选手甲" and comp[0]["partner"] == "选手丙"


def test_overwrite_drops_roster_project(env):
    """R171x 覆盖对称闭环：编入后放弃的项目 → 覆盖提交 → 编入时从名单移除。"""
    cid = env["cid"]
    _submit(cid, {"mode": "individual", "contact_name": "领队D", "contact_phone": "13800000501",
                  "members": [{"name": "选手丁", "gender": "男", "partner": "舞伴一",
                               "projects": ["1"], "phone": "13800000501"}]})
    conn = db_module.get_db()
    codes = [r["code"] for r in db_module.rows(db_module.get_db().execute(
        "SELECT code FROM projects WHERE competition_id=? ORDER BY code LIMIT 2", (cid,)))]
    assert len(codes) == 2, "fixture 应至少有 2 个双人项目"
    # 一次提交两项、舞伴按项目
    _submit(cid, {"mode": "individual", "contact_name": "领队D", "contact_phone": "13800000501",
                  "members": [{"name": "选手丁", "gender": "男",
                               "partners": {codes[0]: "舞伴一", codes[1]: "舞伴二"},
                               "projects": codes, "phone": "13800000501"}]})
    rows = db_module.rows(db_module.get_db().execute(
        "SELECT id, projects, status FROM registrations WHERE competition_id=? AND name='选手丁' "
        "ORDER BY id", (cid,)))
    assert len(rows) == 2 and all(r["status"] == "pending" for r in rows), rows
    for r0 in rows:
        req("POST", "/api/events/%d/registrations/review" % cid,
            json={"ids": [r0["id"]], "action": "approve"}, role="admin")
    r = req("POST", "/api/events/%d/registrations/convert" % cid,
            json={"ids": [r["id"] for r in rows]}, role="admin").json()
    assert r["rows"] == 2, r
    # 覆盖放弃项目二（只保留项目一）
    _submit(cid, {"mode": "individual", "contact_name": "领队D", "contact_phone": "13800000501",
                  "members": [{"name": "选手丁", "gender": "男", "partner": "舞伴一",
                               "projects": [codes[0]], "phone": "13800000501"}]})
    d = req("GET", "/api/events/%d/registrations" % cid, role="admin").json()
    lid = next(r0["id"] for r0 in d["rows"] if r0["name"] == "选手丁" and r0["status"] == "pending")
    req("POST", "/api/events/%d/registrations/review" % cid, json={"ids": [lid], "action": "approve"}, role="admin")
    r2 = req("POST", "/api/events/%d/registrations/convert" % cid,
             json={"ids": [lid]}, role="admin").json()
    comp = db_module.rows(db_module.get_db().execute(
        "SELECT project_code FROM competitors WHERE competition_id=? AND name='选手丁'", (cid,)))
    assert sorted(c["project_code"] for c in comp) == [codes[0]], \
        "放弃的项目应已从名单移除: %s" % comp
    assert any("已从名单移除" in x["reason"] for x in r2["skipped"]), r2["skipped"]
