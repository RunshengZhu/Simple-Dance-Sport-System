#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""R173 报名混沌压测：舞伴互报 × 交替来回修改 × 聚合超限——最恶劣case不产生冲突与超限。"""
import json
import os
import sys
import tempfile

if "server.app" not in sys.modules:
    _TMP = tempfile.mkdtemp(prefix="dsh-chaos-")
    os.environ["DSPORT_DB"] = os.path.join(_TMP, "test.db")
    os.environ["DSPORT_FILES_DIR"] = os.path.join(_TMP, "files")

import asyncio  # noqa: E402
import httpx  # noqa: E402
import pytest  # noqa: E402

from server import app as app_module, db as db_module  # noqa: E402

db_module.init_db()

_SESSIONS = {}
N_PROJ = 12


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
    r = req("POST", "/api/events", json={"name": "混沌压测赛", "date": "", "location": "", "phone": "13806660001"}, role="admin")
    cid = r.json()["id"]
    req("POST", "/api/events/%d/activate" % cid, role="admin")
    for i in range(1, N_PROJ + 1):
        pform = "single" if i > 8 else "double"   # 1-8 双人（舞伴战场），9-12 单人（凑数）
        req("POST", "/api/events/%d/projects" % cid,
            json={"name": "项目%d" % i, "code": str(i), "pform": pform, "phone": "13806660%03d" % i}, role="admin")
    r = req("POST", "/api/events/%d/registrations/settings" % cid,
            json={"reg_open": True, "reg_modes": ["individual"], "reg_note": "", "reg_unit_code": "",
                  "max_projects": 6, "ind_fields": {"gender": "hidden", "unit": "hidden"}}, role="admin")
    assert r.status_code == 200
    return {"cid": cid}


# ---------- 基础工具 ----------

def _submit(cid, name, phone, projects, partner_by=None, partner=None):
    return req("POST", "/api/public/events/%d/register" % cid, json={
        "mode": "individual", "contact_name": name, "contact_phone": phone,
        "members": [{"name": name, "phone": phone, "gender": "",
                     "partner": partner or "",
                     "partners": partner_by or {},
                     "projects": projects}]})


def _rows(cid, name=None, status=None):
    q = "SELECT id, name, contact_phone, projects, partner, partners, status, submit_code, review_note " \
        "FROM registrations WHERE competition_id=%d" % cid
    conds, args = [], []
    if name:
        conds.append("name=?"); args.append(name)
    if status:
        conds.append("status=?"); args.append(status)
    if conds:
        q += " AND " + " AND ".join(conds)
    q += " ORDER BY id"
    return db_module.rows(db_module.get_db().execute(q, args))


def _comp_rows(cid, name=None):
    q = "SELECT number, project_code, name, partner FROM competitors WHERE competition_id=%d" % cid
    if name:
        q += " AND name='%s'" % name
    q += " ORDER BY project_code"
    return db_module.rows(db_module.get_db().execute(q))


def _approve_all(cid, name):
    ids = [r["id"] for r in _rows(cid, name=name, status="pending")]
    if ids:
        r = req("POST", "/api/events/%d/registrations/review" % cid,
                json={"ids": ids, "action": "approve"}, role="admin")
        assert r.status_code == 200, r.text
    return ids


def _convert(cid, ids):
    return req("POST", "/api/events/%d/registrations/convert" % cid, json={"ids": ids}, role="admin")


def _convert_approved(cid, name=None):
    ids = [r["id"] for r in _rows(cid, name=name, status="approved")]
    return _convert(cid, ids)


# ---------- 1. 互报基础 ----------

def test_mutual_basic_dedup(env):
    """A↔B 互报同一双人项目 → 编入只生成一对背号（最早条目），不重复编入。"""
    cid = env["cid"]
    _submit(cid, "互甲", "13900010001", ["1"], partner_by={"1": "互乙"})
    _submit(cid, "互乙", "13900010002", ["1"], partner_by={"1": "互甲"})
    ids_a = _approve_all(cid, "互甲")
    ids_b = _approve_all(cid, "互乙")
    r = _convert(cid, ids_a + ids_b)
    assert r.status_code == 200, r.text
    pairs = _comp_rows(cid, "互甲") + _comp_rows(cid, "互乙")
    proj1 = [c for c in pairs if c["project_code"] == "1"]
    assert len(proj1) == 1, "互报双人项目应只编入一行: %s" % pairs
    assert {proj1[0]["name"], proj1[0]["partner"]} == {"互甲", "互乙"}
    # 重复方的条目被跳过并报告
    skipped = " ".join(s["reason"] for s in r.json()["skipped"])
    assert "重复" in skipped


# ---------- 2. 互报后主报方改舞伴（旧搭档 pending 联动驳回） ----------

def test_mutual_partner_change_rejects_old(env):
    """A↔B 互报后 A 覆盖改与 C 搭档 → B 的 pending 互报条目自动驳回（注明原因）。"""
    cid = env["cid"]
    _submit(cid, "改甲", "13900020001", ["2"], partner_by={"2": "改乙"})
    _submit(cid, "改乙", "13900020002", ["2"], partner_by={"2": "改甲"})
    _submit(cid, "改甲", "13900020001", ["2"], partner_by={"2": "改丙"})   # A 覆盖：B → C
    a_rows = _rows(cid, name="改甲")
    assert len(a_rows) == 1, a_rows
    # 一项目一行模型：该行 partner 列即该项目的舞伴（覆盖后=改丙）
    assert a_rows[0]["partner"] == "改丙", a_rows
    b_rows = _rows(cid, name="改乙")
    assert len(b_rows) == 1 and b_rows[0]["status"] == "rejected", b_rows
    assert "自动驳回" in (b_rows[0]["review_note"] or ""), b_rows
    c_rows = _rows(cid, name="改丙")
    assert not c_rows, "改丙未报名，不应有条目"


# ---------- 3. 舞伴乒乓循环（A: 乙→丙→乙→丙…，乙被驳后重新互报） ----------

def test_partner_pingpong_loop(env):
    """来回改舞伴 4 轮：每人恒 1 条有效 pending、提交码稳定、无条目累积膨胀。"""
    cid = env["cid"]
    _submit(cid, "乒甲", "13900030001", ["3"], partner_by={"3": "乒乙"})
    _submit(cid, "乒乙", "13900030002", ["3"], partner_by={"3": "乒甲"})
    _submit(cid, "乒丙", "13900030003", ["3"], partner_by={"3": "乒甲"})
    first_code = _rows(cid, name="乒甲")[0]["submit_code"]
    phone_of = {"乒乙": "13900030002", "乒丙": "13900030003"}
    for round_, mate in [(1, "乒丙"), (2, "乒乙"), (3, "乒丙"), (4, "乒乙")]:
        # 现任搭档先重新互报（曾被自动驳回的 rejected 行由覆盖删除，补回 pending）
        _submit(cid, mate, phone_of[mate], ["3"], partner_by={"3": "乒甲"})
        # 主报方覆盖到现任搭档 → 旧搭档条目联动驳回
        _submit(cid, "乒甲", "13900030001", ["3"], partner_by={"3": mate})
        a_rows = _rows(cid, name="乒甲")
        assert len(a_rows) == 1, "第%d轮：乒甲应只 1 条 pending（覆盖删旧）：%s" % (round_, a_rows)
        assert a_rows[0]["submit_code"] == first_code, "提交码应沿用最早码"
        old = "乒乙" if mate == "乒丙" else "乒丙"
        for who, want in [(old, "rejected"), (mate, "pending")]:
            w_rows = [r for r in _rows(cid, name=who) if r["status"] in ("pending", "rejected")]
            live = [r for r in w_rows if r["status"] == want]
            assert live, "第%d轮：%s 应有 %s 条目（%s）" % (round_, who, want, w_rows)
    # 收敛：convert 不冲突（逐人过滤编入）
    for who in ("乒甲", "乒乙", "乒丙"):
        ids_w = _approve_all(cid, who)
        if ids_w:
            r = _convert(cid, ids_w)
            assert r.status_code == 200, r.text
    proj3 = [c for c in _comp_rows(cid) if c["project_code"] == "3"]
    assert len(proj3) == 1, "乒乓收敛后双人项目只 1 行: %s" % proj3


# ---------- 4. 项目集合交替来回修改（审核/编入交错） ----------

def test_project_set_pingpong_with_convert(env):
    """{1,2}→编→{2,3}→编→{1,3}→编：名单随最新批次收敛，无重复行、放弃项被移除。"""
    cid = env["cid"]
    name, phone = "集乒", "13900040001"
    for projects in (["1", "2"], ["2", "3"], ["1", "3"]):
        _submit(cid, name, phone, projects, partner_by={"1": "伴一", "2": "伴二", "3": "伴三"})
        _approve_all(cid, name)
        r = _convert_approved(cid, name)
        assert r.status_code == 200, r.text
    roster = sorted(c["project_code"] for c in _comp_rows(cid, name))
    assert roster == ["1", "3"], "名单应收敛到最新批次 {1,3}（旧的被同步移除）: %s" % roster
    assert len(_comp_rows(cid, name)) == len(set(c["number"] for c in _comp_rows(cid, name))), "一人一号"
    # 非侧行（rejected 历史）不进名单
    hist = _rows(cid, name=name, status="rejected")
    assert len(hist) >= 1, "放弃项目应留 rejected 痕迹"


# ---------- 5. 编入后改舞伴乒乓（R171v 幂等升级，背号不变） ----------

def test_converted_partner_pingpong(env):
    """编入后 A 的舞伴 伴一→伴二→伴一 来回改：背号恒定、名单舞伴=最新、无重复行。"""
    cid = env["cid"]
    name, phone = "号乒", "13900050001"
    numbers = set()
    for mate in ("号伴一", "号伴二", "号伴一"):
        _submit(cid, name, phone, ["4"], partner_by={"4": mate})
        _approve_all(cid, name)
        r = _convert_approved(cid, name)
        assert r.status_code == 200, r.text
        rows = _comp_rows(cid, name)
        assert len(rows) == 1, "每轮编入后名单恒 1 行: %s" % rows
        assert rows[0]["partner"] == mate, "舞伴应为最新: %s" % rows
        numbers.add(rows[0]["number"])
    assert len(numbers) == 1, "背号应跨轮稳定: %s" % numbers


# ---------- 6. 跨手机号：最新批次胜出（收敛语义，不累积超限） ----------

def test_cross_phone_latest_batch_wins(env):
    """同名两手机号先后各报 6 项：第二批编入后名单收敛到最新批次 6 行
    （覆盖语义=最新提交为准；旧项目随名单同步移除并留痕），不产生 12 行超限。"""
    cid = env["cid"]
    name = "跨批"
    _submit(cid, name, "13900060001", ["1", "2", "3", "4", "5", "6"])
    _approve_all(cid, name)
    r = _convert_approved(cid, name)
    assert r.status_code == 200, r.text
    assert len(_comp_rows(cid, name)) == 6
    _submit(cid, name, "13900060002", ["7", "8", "9", "10", "11", "12"])
    _approve_all(cid, name)
    r2 = _convert_approved(cid, name)
    assert r2.status_code == 200, r2.text
    roster = sorted(c["project_code"] for c in _comp_rows(cid, name))
    assert roster == ["10", "11", "12", "7", "8", "9"], "名单应收敛到最新批次: %s" % roster
    numbers = {c["number"] for c in _comp_rows(cid, name)}
    assert len(numbers) == 1, "一人一号"
    skipped = " ".join(s0["reason"] for s0 in r2.json()["skipped"])
    assert skipped.count("已从名单移除") == 6, "旧 6 项应随同步移除留痕"


# ---------- 6b. 最恶劣错序：旧批准批次在最新批次之后编入（终态超限必须 400） ----------

def test_stale_disjoint_batch_convert_overlimit(env):
    """roster={1..6}(desired 同) 时编入更早获批的 disjoint {7..12}：
    终态名单 = 旧 6 行 ∪ 新 6 行 = 12 > 限报 6 → 硬校验 400 拒编。"""
    cid = env["cid"]
    name = "错批"
    _submit(cid, name, "13900061001", ["1", "2", "3", "4", "5", "6"])
    _approve_all(cid, name)
    assert _convert_approved(cid, name).status_code == 200
    # 先报 {7..12} 并获批（暂不编入）
    _submit(cid, name, "13900061002", ["7", "8", "9", "10", "11", "12"])
    ids7 = _approve_all(cid, name)
    # 再提交一次 {1..6}（成为最新批次 → desired={1..6}，与在册一致）
    _submit(cid, name, "13900061003", ["1", "2", "3", "4", "5", "6"])
    _approve_all(cid, name)
    # 编入更早的 disjoint 批次 → 终态 12 > 6 → 400
    r = _convert(cid, ids7)
    assert r.status_code == 400, "错序编入应触发终态超限 400: %s" % r.text
    assert len(_comp_rows(cid, name)) == 6, "名单不得超限"


# ---------- 7. 同批跨手机号聚合超限（已有口径回归） ----------

def test_same_batch_cross_phone_overlimit(env):
    """同批两手机号各 6 项一起编入 → 聚合 12 > 6 → 400。"""
    cid = env["cid"]
    name = "同批"
    _submit(cid, name, "13900070001", ["1", "2", "3", "4", "5", "6"])
    _submit(cid, name, "13900070002", ["5", "6", "7", "8", "9", "10"])
    _approve_all(cid, name)
    r = _convert_approved(cid, name)
    assert r.status_code == 400, r.text


# ---------- 8. 单次超限 / 临界 ----------

def test_submit_limit_edges(env):
    cid = env["cid"]
    r = _submit(cid, "超限员", "13900080001", ["1", "2", "3", "4", "5", "6", "7"])
    assert r.status_code == 400, "单次 7 项应 400"
    r = _submit(cid, "临界员", "13900080002", ["1", "2", "3", "4", "5", "6"])
    assert r.status_code == 200, "单次恰 6 项应通过: %s" % r.text


# ---------- 9. 双方互报各 6 项（含 3 个共同双人项目） ----------

def test_mutual_six_each_convert(env):
    """A、B 各报 6 项（其中 3 个双人互报）→ 编入后各自背号 1 个、各 6 行、互报项只 1 行。"""
    cid = env["cid"]
    a, b = "双六甲", "双六乙"
    _submit(cid, a, "13900090001", ["1", "2", "3", "9", "10", "11"],
            partner_by={"1": b, "2": b, "3": b})
    _submit(cid, b, "13900090002", ["1", "2", "3", "9", "10", "11"],
            partner_by={"1": a, "2": a, "3": a})
    ids_a = _approve_all(cid, a)
    ids_b = _approve_all(cid, b)
    r = _convert(cid, ids_a + ids_b)
    assert r.status_code == 200, r.text
    ra, rb = _comp_rows(cid, a), _comp_rows(cid, b)
    # 互报同项目只编最早一条（A 侧）：A 6 行（3 双人+3 单人），B 的重复双人项被跳过、
    # 仅单人项入册 3 行——同对同项目全册只 1 行，不产生两组背号
    assert len(ra) == 6, (ra, rb)
    assert len(rb) == 3, (ra, rb)
    assert {c["project_code"] for c in rb} == {"9", "10", "11"}, rb
    assert len(set(c["number"] for c in ra)) == 1 and len(set(c["number"] for c in rb)) == 1
    for p in ("1", "2", "3"):
        pairrows = [c for c in ra + rb if c["project_code"] == p]
        assert len(pairrows) == 1, "互报项目 %s 应只 1 行: %s" % (p, pairrows)
        assert pairrows[0]["partner"] == b, "互报行舞伴应为 B: %s" % pairrows


# ---------- 10. 同次提交内项目重复 ----------

def test_same_submit_duplicate_projects(env):
    cid = env["cid"]
    r = _submit(cid, "复项员", "13900100001", ["1", "1", "2"])
    assert r.status_code == 200, r.text
    rows = _rows(cid, name="复项员", status="pending")
    assert len(rows) == 2, "重复项目应合并为一项目一行: %s" % [x["projects"] for x in rows]


# ---------- 10b. 自批不得自报查重警告（一项目一行模型回归） ----------

def test_no_self_dup_warning(env):
    """一次提交多项目（同名多行）/覆盖再提交：警告里不得出现自我查重
    （「该选手姓名已有其他报名条目」只应来自跨手机号等真他处报名）。"""
    cid = env["cid"]
    r = _submit(cid, "自报案", "13900120001", ["1", "2", "9"])
    assert r.status_code == 200, r.text
    w1 = r.json()["warnings"]
    assert not any("已有其他报名条目" in w for w in w1), w1
    r2 = _submit(cid, "自报案", "13900120001", ["2", "9", "10"])
    assert r2.status_code == 200, r2.text
    w2 = r2.json()["warnings"]
    assert not any("已有其他报名条目" in w for w in w2), w2
    # 跨手机号的同名条目 → 真他处报名，应有警告
    r3 = _submit(cid, "自报案", "13900120002", ["1"])
    assert r3.status_code == 200, r3.text
    assert any("已有其他报名条目" in w for w in r3.json()["warnings"]), r3.json()["warnings"]


# ---------- 11. 高频交替覆盖（8 轮随机交错集合）不变式 ----------

def test_rapid_alternating_overwrites(env):
    """8 轮交替改集合/舞伴：每轮后有效行数=批大小、提交码稳定、无双胞胎行。"""
    cid = env["cid"]
    name, phone = "高频员", "13900110001"
    sets = [["1", "2"], ["2", "9"], ["9", "10", "3"], ["3"], ["1", "3", "9"],
            ["4"], ["4", "5"], ["5", "6"]]
    first_code = None
    for projects in sets:
        _submit(cid, name, phone, projects,
                partner_by={c: "伴%s" % c for c in projects})
        rows = _rows(cid, name=name, status="pending")
        assert len(rows) == len(projects), "轮 %s：pending 行数应=项目数: %s" % (projects, rows)
        codes = {r["submit_code"] for r in rows}
        if first_code is None:
            first_code = codes
        assert codes == first_code, "提交码应稳定: %s vs %s" % (codes, first_code)
        projs = [r["projects"] for r in rows]
        assert len(projs) == len(set(projs)), "无重复项目行: %s" % projs
