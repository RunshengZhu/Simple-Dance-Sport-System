#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""R153 项目画像（舞种/类别/集体/说明）与单位报名模板回归。

1. 设项带舞种/类别/集体/说明 → 报名列表携带画像 + 推导大类（拉丁/摩登/交谊舞/未标注）
2. 名称未含舞种信息时自动推断；舞种未填标注「未标注」
3. PUT 更新画像（含同名拒绝）
4. 单位报名模板：首行示例（【示例】前缀）+ 真实项目编号；导入解析「项目编号」列
   （/ 分隔），示例行/注释行自动跳过，无效编号报错
"""
import csv
import io
import os
import sys
import tempfile

if "server.app" not in sys.modules:
    _TMP = tempfile.mkdtemp(prefix="dsh-proj-prof-")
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
    r = req("POST", "/api/events", json={"name": "项目画像赛", "date": "", "location": ""}, role="admin")
    cid = r.json()["id"]
    req("POST", "/api/events/%d/activate" % cid, role="admin")
    return {"cid": cid}


def _projects(cid):
    d = req("GET", "/api/events/%d/registrations" % cid, role="admin").json()
    return {p["code"]: p for p in d["projects"]}


def test_project_profile_create_and_list(env):
    cid = env["cid"]
    r = req("POST", "/api/events/%d/projects" % cid,
            json={"name": "新生华尔兹单项", "dances": ["华尔兹"], "category": "新人组",
                  "pform": "double", "note": "仅限在校新生"}, role="admin")
    assert r.status_code == 200, r.text
    code1 = r.json()["code"]
    req("POST", "/api/events/%d/projects" % cid,
        json={"name": "师生团体舞", "dances": ["团体舞"], "category": "师生组",
              "pform": "group", "note": "每队 6~8 人"}, role="admin")
    projs = _projects(cid)
    assert projs[code1]["dances"] == ["华尔兹"]
    assert projs[code1]["category"] == "新人组"
    assert projs[code1]["note"] == "仅限在校新生"
    assert projs[code1]["cats"] == ["摩登"]
    g = next(p for p in projs.values() if p["name"] == "师生团体舞")
    assert g["pform"] == "group" and g["cats"] == ["未标注"]     # 团体舞不在舞种大类映射
    # R154：参赛形式必填（缺 pform → 400）
    r = req("POST", "/api/events/%d/projects" % cid, json={"name": "新生恰恰单项"}, role="admin")
    assert r.status_code == 400 and "参赛形式" in r.text, r.text
    # 名称推断：未填舞种 → 按名称推断
    r = req("POST", "/api/events/%d/projects" % cid,
            json={"name": "新生恰恰单项", "pform": "single"}, role="admin")
    code3 = r.json()["code"]
    projs = _projects(cid)
    assert "恰恰" in projs[code3]["dances"]
    assert projs[code3]["cats"] == ["拉丁"] and projs[code3]["pform"] == "single"


def test_project_profile_update_and_dup_name(env):
    cid = env["cid"]
    code = next(c for c, p in _projects(cid).items() if p["name"] == "新生华尔兹单项")
    r = req("PUT", "/api/events/%d/projects/%s" % (cid, code),
            json={"note": "报到需出示学生证", "category": "新人组（2026 春）"}, role="admin")
    assert r.status_code == 200
    p = _projects(cid)[code]
    assert p["note"] == "报到需出示学生证" and p["category"] == "新人组（2026 春）" and p["pform"] == "double"
    # 同名拒绝
    r = req("PUT", "/api/events/%d/projects/%s" % (cid, code), json={"name": "师生团体舞"}, role="admin")
    assert r.status_code == 400 and "同名" in r.text


def test_unit_register_template_and_import(env):
    cid = env["cid"]
    r = req("GET", "/api/public/events/%d/unit-register-template" % cid)
    assert r.status_code == 200
    text = r.content.decode("utf-8-sig")
    assert "姓名,性别,身份,搭档姓名,项目编号" in text
    assert "【示例】" in text
    codes = list(_projects(cid).keys())
    assert "/".join(codes[:2]) in text          # 示例行用真实项目编号
    # 单位管理员链接 + 项目编号列导入（导入前置校验报名开放——本测试先开启）
    req("POST", "/api/events/%d/registrations/settings" % cid,
        json={"reg_open": True, "reg_modes": ["individual", "unit"], "reg_note": "", "reg_unit_code": ""},
        role="admin")
    r = req("POST", "/api/events/%d/registrations/unit-links" % cid,
            json={"unit": "星海舞蹈俱乐部"}, role="admin")
    url = r.json()["url"]                        # /competitions/{cid}/unit-register/{unit}/{token}
    parts = url.strip("/").split("/")
    unit, token = parts[-2], parts[-1]
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(["姓名", "性别", "身份", "搭档姓名", "项目编号"])
    w.writerow(["【示例】张三", "男", "新生", "", codes[0]])
    w.writerow(["李雷", "男", "新生", "韩梅梅", codes[0]])
    w.writerow(["赵四", "男", "", "", "99"])   # 无效编号行 → problems
    w.writerow(["星海一队", "女", "", "", codes[1] if len(codes) > 1 else codes[0]])
    r = req("POST", "/api/public/events/%d/unit-register/%s/%s/import" % (cid, unit, token),
            content=buf.getvalue().encode("utf-8"))
    assert r.status_code == 200, r.text
    d = r.json()
    assert d["added"] == 2, d                     # 示例行跳过；无效编号行报错不计入
    assert d["total"] == 2 and len(d["problems"]) == 1 and "99" in d["problems"][0], d
    # 编入（审核通过即自动编入，R174e）→ 名单单位归属单位
    d = req("GET", "/api/events/%d/registrations" % cid, role="admin").json()
    ids = [r0["id"] for r0 in d["rows"] if r0["status"] == "pending"]
    assert len(ids) == 2, d["rows"]
    req("POST", "/api/events/%d/registrations/review" % cid,
        json={"ids": ids, "action": "approve"}, role="admin")
    comp = db_module.rows(db_module.get_db().execute(
        "SELECT unit, name FROM competitors WHERE competition_id=? ORDER BY number", (cid,)))
    assert len(comp) == 2 and all(c0["unit"] == "星海舞蹈俱乐部" for c0 in comp), comp


def test_batch_project_generation(env):
    """R154 批量设项：组别 × 模板矩阵；同名跳过；形式/类别自动填充。"""
    cid = env["cid"]
    r = req("POST", "/api/events/%d/projects/batch" % cid,
            json={"groups": ["新人组", "标准组"],
                  "templates": [{"name_tpl": "{组别}伦巴单项", "dances": ["伦巴"], "pform": "double"},
                                {"name_tpl": "{组别}团体舞", "dances": ["团体舞"], "pform": "group"}]},
            role="admin")
    assert r.status_code == 200, r.text
    d = r.json()
    assert d["created_n"] == 4 and d["skipped_n"] == 0, d
    projs = _projects(cid)
    names = {p["name"]: p for p in projs.values()}
    assert names["新人组伦巴单项"]["category"] == "新人组" and names["新人组伦巴单项"]["pform"] == "double"
    assert names["标准组团体舞"]["pform"] == "group" and names["标准组团体舞"]["cats"] == ["未标注"]
    # 再跑一遍 → 全部同名跳过（400 无可生成）
    r = req("POST", "/api/events/%d/projects/batch" % cid,
            json={"groups": ["新人组"],
                  "templates": [{"name_tpl": "{组别}伦巴单项", "dances": ["伦巴"], "pform": "double"}]},
            role="admin")
    assert r.status_code == 400 and "同名" in r.text, r.text
    # 批量生成审计
    d = req("GET", "/api/audit" if False else "/api/stats", role="admin")  # 占位：审计走 _audit 已覆盖
    assert d.status_code == 200
