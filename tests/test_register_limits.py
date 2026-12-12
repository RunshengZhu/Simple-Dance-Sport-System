#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""R156 限报回归：每人限报项目数 / 每单位限报条目数（0=不限）。"""
import os
import sys
import tempfile

if "server.app" not in sys.modules:
    _TMP = tempfile.mkdtemp(prefix="dsh-reglim-")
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
    r = req("POST", "/api/events", json={"name": "限报回归赛", "phone": "13812566239"}, role="admin")
    cid = r.json()["id"]
    req("POST", "/api/events/%d/activate" % cid, role="admin")
    for name in ("华尔兹单项", "恰恰单项", "伦巴单项", "团体舞"):
        pf = "group" if name == "团体舞" else "double"
        req("POST", "/api/events/%d/projects" % cid, json={"name": name, "pform": pf}, role="admin")
    r = req("POST", "/api/events/%d/registrations/settings" % cid,
            json={"reg_open": True, "reg_modes": ["individual", "unit"], "reg_note": "",
                  "reg_unit_code": "", "max_projects": 2, "max_unit_entries": 3},
            role="admin")
    assert r.status_code == 200
    return {"cid": cid}


def test_settings_persist(env):
    d = req("GET", "/api/events/%d/registrations" % env["cid"], role="admin").json()
    assert d["settings"]["max_projects"] == 2
    assert d["settings"]["max_unit_entries"] == 3


def test_individual_over_project_limit(env):
    cid = env["cid"]
    # 限报 2 项，选 3 项 → 400
    r = req("POST", "/api/public/events/%d/register" % cid,
            json={"mode": "individual", "contact_name": "超额选手", "contact_phone": "13800000001",
                  "members": [{"name": "超额选手", "gender": "男", "projects": ["1", "2", "3"], "phone": "13893336161"}]})
    assert r.status_code == 400 and "限报 2" in r.text, r.text
    # 2 项 → 通过
    r = req("POST", "/api/public/events/%d/register" % cid,
            json={"mode": "individual", "contact_name": "合规选手", "contact_phone": "13800000002",
                  "members": [{"name": "合规选手", "gender": "男", "projects": ["1", "2"], "phone": "13885451836"}]})
    assert r.status_code == 200


def test_unit_over_entry_limit(env):
    cid = env["cid"]
    # 限报 3 条：已有合规选手 1 条（个人不计单位），星海单位报 3 条正好 → 通过
    r = req("POST", "/api/public/events/%d/register" % cid,
            json={"mode": "unit", "unit": "限报测试队", "contact_name": "教练", "contact_phone": "13800000003",
                  "members": [{"name": "队员甲", "gender": "男", "projects": ["1"], "phone": "13865975598"},
                              {"name": "队员乙", "gender": "女", "projects": ["2"], "phone": "13883797780"},
                              {"name": "队员丙", "gender": "男", "projects": ["3"], "phone": "13848597592"}]})
    assert r.status_code == 200, r.text
    # 再报 1 条 → 超出 → 400
    r = req("POST", "/api/public/events/%d/register" % cid,
            json={"mode": "unit", "unit": "限报测试队", "contact_name": "教练", "contact_phone": "13800000003",
                  "members": [{"name": "队员丁", "gender": "男", "projects": ["1"], "phone": "13856112053"}]})
    assert r.status_code == 400 and "限报 3" in r.text, r.text
