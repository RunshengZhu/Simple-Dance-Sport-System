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
    """R174e 通过即自动编入——返回审核响应（convert 摘要在 .json()["convert"]）。"""
    ids = [r["id"] for r in _rows(cid, name=name, status="pending")]
    if ids:
        r = req("POST", "/api/events/%d/registrations/review" % cid,
                json={"ids": ids, "action": "approve"}, role="admin")
        print("  [approve-all]", name, "ids:", len(ids), "resp:", {k: (v if not isinstance(v, dict) else "...") for k, v in r.json().items()})
        assert r.status_code == 200, r.text
        return ids, r
    print("  [approve-all] NO PENDING for", name)
    return ids, None


def _convert(cid, ids):
    return req("POST", "/api/events/%d/registrations/convert" % cid, json={"ids": ids}, role="admin")


# ---------- 1. 互报基础 ----------

def test_mutual_basic_dedup(env):
    """A↔B 互报同一双人项目 → 编入只生成一对背号（最早条目），不重复编入。"""
    cid = env["cid"]
    _submit(cid, "互甲", "13900010001", ["1"], partner_by={"1": "互乙"})
    _submit(cid, "互乙", "13900010002", ["1"], partner_by={"1": "互甲"})
    _, resp_a = _approve_all(cid, "互甲")
    _, resp_b = _approve_all(cid, "互乙")
    pairs = _comp_rows(cid, "互甲") + _comp_rows(cid, "互乙")
    proj1 = [c for c in pairs if c["project_code"] == "1"]
    assert len(proj1) == 1, "互报双人项目应只编入一行: %s" % pairs
    assert {proj1[0]["name"], proj1[0]["partner"]} == {"互甲", "互乙"}
    # 重复方的条目被跳过并报告（互报对方已在名单）
    skipped = " ".join(s0["reason"] for s0 in (resp_b.json().get("convert") or {}).get("skipped", []))
    assert "互报对方已在名单" in skipped, skipped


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
        _approve_all(cid, who)   # R174e 通过即自动编入
    proj3 = [c for c in _comp_rows(cid) if c["project_code"] == "3"]
    assert len(proj3) == 1, "乒乓收敛后双人项目只 1 行: %s" % proj3


# ---------- 4. 项目集合交替来回修改（审核/编入交错） ----------

def test_project_set_pingpong_with_convert(env):
    """{1,2}→编→{2,3}→编→{1,3}→编：名单随最新批次收敛，无重复行、放弃项被移除。"""
    cid = env["cid"]
    name, phone = "集乒", "13900040001"
    for projects in (["1", "2"], ["2", "3"], ["1", "3"]):
        _submit(cid, name, phone, projects, partner_by={"1": "伴一", "2": "伴二", "3": "伴三"})
        _approve_all(cid, name)   # 通过即自动编入
    roster = sorted(c["project_code"] for c in _comp_rows(cid, name))
    assert roster == ["1", "3"], "名单应收敛到最新批次 {1,3}（旧的被同步移除）: %s" % roster
    nums = {c["number"] for c in _comp_rows(cid, name)}
    assert len(nums) == 1, "一人一号（跨批次沿用同号）: %s" % nums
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
        _approve_all(cid, name)   # 通过即自动编入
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
    _, r1 = _approve_all(cid, name)
    assert len(_comp_rows(cid, name)) == 6
    _submit(cid, name, "13900060002", ["7", "8", "9", "10", "11", "12"])
    _, r2 = _approve_all(cid, name)
    roster = sorted(c["project_code"] for c in _comp_rows(cid, name))
    assert roster == ["10", "11", "12", "7", "8", "9"], "名单应收敛到最新批次: %s" % roster
    numbers = {c["number"] for c in _comp_rows(cid, name)}
    assert len(numbers) == 1, "一人一号"
    skipped = " ".join(s0["reason"] for s0 in ((r2.json().get("convert") or {}).get("skipped", [])))
    assert skipped.count("已从名单移除") == 6, "旧 6 项应随同步移除留痕: %s" % skipped


# ---------- 6b. 高频换批流失：名单恒收敛最新批次、永不超限 ----------

def test_roster_never_overlimit_under_churn(env):
    """R174e 自动编入下的最恶劣流失：连换三批（6→6 disjoin→6），每批通过即编入，
    名单必须始终收敛到最新批次且行数不超限。"""
    cid = env["cid"]
    name = "错批"
    for phone, projs in (("13900061001", ["1", "2", "3", "4", "5", "6"]),
                         ("13900061002", ["7", "8", "9", "10", "11", "12"]),
                         ("13900061003", ["2", "3", "4", "5", "6", "7"])):
        _submit(cid, name, phone, projs)
        _approve_all(cid, name)
        roster = _comp_rows(cid, name)
        assert len(roster) <= 6, "名单超限: %s" % roster
    final = sorted(c["project_code"] for c in roster)
    assert final == sorted(["2", "3", "4", "5", "6", "7"]), "最终收敛最新批次: %s" % final
    assert len({c["number"] for c in roster}) == 1


# ---------- 7. 同批跨手机号聚合超限（已有口径回归） ----------

def test_same_batch_cross_phone_overlimit(env):
    """同批两手机号各 6 项聚合超限：通过生效但自动编入被硬校验拦下，
    convert_error 明确提示超限，名单不得落超限行。"""
    cid = env["cid"]
    name = "同批"
    _submit(cid, name, "13900070001", ["1", "2", "3", "4", "5", "6"])
    _submit(cid, name, "13900070002", ["5", "6", "7", "8", "9", "10"])
    _, resp = _approve_all(cid, name)
    err = resp.json().get("convert_error") or ""
    assert "超过限报" in err, resp.json()
    assert not _comp_rows(cid, name), "名单不得落超限行"


# ---------- 7b. 舞伴同层限报（R174i） ----------

def test_partner_level_overlimit_submit(env):
    """舞伴与报项选手同层级核算限报：乙自报 5 项后，被甲填报 2 个新双人项目
    （合计 7 > 6）→ 400 拒绝；控制组：只填报 1 项（合计 6）→ 通过。"""
    cid = env["cid"]
    # 乙自报 5 项（4 单人 + 1 双人自带舞伴）
    _submit(cid, "限伴乙", "13900130002", ["9", "10", "11", "12", "1"], partner_by={"1": "乙伴自填"})
    # 甲把乙填为舞伴，报 2 个新双人项目 → 乙合计 7 > 6
    r = _submit(cid, "限伴甲", "13900130001", ["2", "3"], partner_by={"2": "限伴乙", "3": "限伴乙"})
    assert r.status_code == 400, r.text
    assert "限伴乙" in r.text and "超过限报" in r.text, r.text
    # 落库不应有甲的行（校验在写入前拒绝）
    assert not _rows(cid, name="限伴甲"), "拒绝提交不应落库"
    # 控制组：只填报 1 个新项目 → 乙合计 6 → 通过
    r2 = _submit(cid, "限伴甲", "13900130001", ["2"], partner_by={"2": "限伴乙"})
    assert r2.status_code == 200, r2.text
    rows = _rows(cid, name="限伴甲")
    assert len(rows) == 1 and rows[0]["projects"] == "2", rows


def test_convert_partner_level_overlimit(env):
    """编入端参与者级终态校验：绕过提交端的历史/遗留条目（DB 直插 approved）
    编入将使舞伴超限 → 400 拒编，错误注明舞伴超限。"""
    cid = env["cid"]
    _submit(cid, "编限乙", "13900130012", ["1", "2", "3", "4", "5", "6"], partner_by={"1": "乙自舞", "2": "乙自舞"})
    _approve_all(cid, "编限乙")
    assert len(_comp_rows(cid, "编限乙")) == 6
    # 遗留 approved 行（如历史导入/旧流程）：甲把编限乙填到新项目 7
    conn = db_module.get_db()
    conn.execute(
        "INSERT INTO registrations(competition_id, mode, name, gender, contact_name, contact_phone, "
        "partner, projects, status, submit_code, note) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
        (cid, "individual", "编限甲", "男", "编限甲", "13900130011",
         "编限乙", "7", "approved", "BMLEGACY", "历史遗留"))
    conn.commit()
    rid = db_module.rows(conn.execute(
        "SELECT id FROM registrations WHERE name='编限甲'"))[0]["id"]
    r = _convert(cid, [rid])
    assert r.status_code == 400, r.text
    assert "超过限报" in r.text and "编限乙" in r.text, r.text
    assert not _comp_rows(cid, "编限甲"), "超限编入不得落名单"
    # 该行保持 approved（编入被拒不改状态），可处理后重试
    assert _rows(cid, name="编限甲")[0]["status"] == "approved"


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
    _, resp_a = _approve_all(cid, a)
    _dbg = _rows(cid, name=b)
    print("  [dbg] 乙行:", [(x["id"], x["projects"], x["status"], x["partner"]) for x in _dbg])
    _, resp_b = _approve_all(cid, b)
    assert resp_b.json()["convert"]["entries"] == 6, resp_b.json()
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
