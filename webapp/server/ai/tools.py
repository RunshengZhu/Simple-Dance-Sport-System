#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""AI 助手工具层（M1：筹备域只读 + 筹备写工具）。

约定（v4 方案 §4）：
- comp_id 由端点按会话钳制注入，模型传参一律忽略；
- 全部走服务端同源校验（镜像现有 API 的校验逻辑），错误用类型化 code；
- 写操作四件套：钳制 → 校验 → _audit（由端点统一记）→ 回读最新状态；
- 需要 confirm 的工具必须显式传 confirm=true（模型须先向用户复述影响）。
"""
import json
import re

from server import db


class ToolError(Exception):
    def __init__(self, code, message):
        super().__init__(message)
        self.code = code
        self.message = message


# ---------------------------------------------------------------- 查询类

def _proj_counts(conn, comp_id):
    return conn.execute("SELECT COUNT(*) c FROM projects WHERE competition_id=?", (comp_id,)).fetchone()["c"]


def tool_comp_snapshot(conn, comp_id, actor):
    comp = db.rowdict(conn.execute("SELECT * FROM competitions WHERE id=?", (comp_id,)).fetchone())
    if not comp:
        raise ToolError("NO_DATA", "当前赛事不存在")
    evs = db.rows(conn.execute(
        "SELECT status, COUNT(*) n FROM events WHERE competition_id=? GROUP BY status", (comp_id,)))
    from server.app import _reg_conflicts
    conflicts = _reg_conflicts(conn, comp_id)
    return {
        "competition": {"id": comp["id"], "name": comp["name"], "date": comp.get("date"),
                        "location": comp.get("location")},
        "projects_n": _proj_counts(conn, comp_id),
        "registrations": {r["status"]: r["n"] for r in db.rows(conn.execute(
            "SELECT status, COUNT(*) n FROM registrations WHERE competition_id=? GROUP BY status", (comp_id,)))},
        "conflicts_n": len(conflicts),
        "events_by_status": {r["status"]: r["n"] for r in evs},
        "judges_n": conn.execute("SELECT COUNT(*) c FROM judges WHERE competition_id=?", (comp_id,)).fetchone()["c"],
    }


def tool_reg_stats(conn, comp_id, actor):
    rows = db.rows(conn.execute(
        "SELECT status, COUNT(*) n FROM registrations WHERE competition_id=? GROUP BY status", (comp_id,)))
    if not rows:
        raise ToolError("NO_DATA", "当前赛事还没有任何报名")
    out = {r["status"]: r["n"] for r in rows}
    out["total"] = sum(r["n"] for r in rows)
    return out


def tool_registrations_list(conn, comp_id, actor, status="pending", limit=50):
    if status not in ("pending", "approved", "rejected", "imported"):
        raise ToolError("BAD_ARGS", "status 须为 pending/approved/rejected/imported")
    rows = db.rows(conn.execute(
        "SELECT id, name, contact_name, status, projects, team_members FROM registrations "
        "WHERE competition_id=? AND status=? ORDER BY id LIMIT ?", (comp_id, status, int(limit))))
    if not rows:
        raise ToolError("NO_DATA", "没有 %s 状态的报名条目" % status)
    return {"status": status, "count": len(rows), "items": [
        {"id": r["id"], "name": r["name"], "contact": r["contact_name"],
         "partners": json.loads(r["partners"] or "{}") if r["partners"] else {},
         "projects": r.get("projects"), "team_members": r.get("team_members")} for r in rows]}


def tool_conflicts_list(conn, comp_id, actor):
    from server.app import _reg_conflicts
    rows = _reg_conflicts(conn, comp_id)
    if not rows:
        raise ToolError("NO_DATA", "当前赛事没有报名冲突")
    return {"count": len(rows), "items": [
        {k: r.get(k) for k in r.keys() if k in ("type", "kind", "detail", "items", "a", "b", "name", "reason")}
        for r in rows[:50]]}


def tool_schedule_structure(conn, comp_id, actor):
    evs = db.rows(conn.execute(
        "SELECT e.code, e.name, e.project_code, e.round, e.scoring_type, e.status, e.run_seq, "
        "(SELECT COUNT(*) FROM event_competitors x WHERE x.event_id=e.id) roster_n "
        "FROM events e WHERE e.competition_id=? ORDER BY COALESCE(e.run_seq, 9999), e.project_code, e.code",
        (comp_id,)))
    if not evs:
        raise ToolError("NO_DATA", "尚未编排任何场次")
    return {"events_n": len(evs), "events": [
        {"code": e["code"], "name": e["name"], "project": e["project_code"], "round": e["round"],
         "scoring_type": e["scoring_type"], "status": e["status"], "run_seq": e["run_seq"],
         "roster_n": e["roster_n"]} for e in evs[:80]]}


def tool_runboard_status(conn, comp_id, actor):
    evs = db.rows(conn.execute(
        "SELECT id, code, name, status, run_seq FROM events WHERE competition_id=? "
        "ORDER BY COALESCE(run_seq, 9999)", (comp_id,)))
    if not evs:
        raise ToolError("NO_DATA", "尚无场次")
    out = []
    for e in evs:
        total = conn.execute("SELECT COUNT(*) c FROM event_competitors WHERE event_id=?", (e["id"],)).fetchone()["c"]
        checked = conn.execute("SELECT COUNT(*) c FROM event_competitors WHERE event_id=? AND checked_in=1",
                               (e["id"],)).fetchone()["c"]
        out.append({"seq": e["run_seq"], "name": e["name"], "status": e["status"],
                    "checked": "%d/%d" % (checked, total)})
    return {"events": out[:80]}


def tool_team_standings(conn, comp_id, actor):
    from core import team_standing
    try:
        rows = team_standing.compute_team_standings(conn, comp_id)
    except Exception as e:
        raise ToolError("NO_DATA", "团体总分暂不可算：%s" % str(e)[:80])
    if not rows:
        raise ToolError("NO_DATA", "暂无已计算场次，团体总分无法生成")
    return {"units": len(rows), "top": rows[:10]}


def tool_roster_lookup(conn, comp_id, actor, query=""):
    q = str(query or "").strip()
    if not q:
        raise ToolError("BAD_ARGS", "请提供背号或姓名关键词")
    from server.app import _display_names
    names = _display_names(conn, comp_id)
    hits = []
    for num, disp in names.items():
        if q in num or q in disp:
            hits.append({"number": num, "name": disp})
        if len(hits) >= 20:
            break
    if not hits:
        raise ToolError("NO_DATA", "没有匹配「%s」的选手" % q)
    return {"matches": hits}


def tool_prep_checklist(conn, comp_id, actor):
    snaps = tool_comp_snapshot(conn, comp_id, actor)
    evs = snaps["events_by_status"]
    gaps = []
    if snaps["judges_n"] == 0: gaps.append("尚未导入裁判")
    if snaps["projects_n"] == 0: gaps.append("尚未设项")
    if "pending" in snaps["registrations"] and snaps["registrations"]["pending"]: gaps.append("有待审核报名")
    if snaps["conflicts_n"]: gaps.append("有 %d 条报名冲突待裁决" % snaps["conflicts_n"])
    if not evs: gaps.append("尚未编排赛程")
    if evs.get("calculated"): gaps.append("有 %d 场已计算未发布" % evs["calculated"])
    return {"snapshot": snaps, "gaps": gaps or ["筹备清单已就绪 ✓"]}


# ---------------------------------------------------------------- 写类

def tool_project_create(conn, comp_id, actor, name="", dances="", pform="single", category="", note=""):
    name = str(name or "").strip()[:60]
    if not name:
        raise ToolError("BAD_ARGS", "项目名称必填")
    if pform not in ("single", "double", "group"):
        raise ToolError("BAD_ARGS", "参赛形式须为 single/double/group")
    dup = conn.execute("SELECT code FROM projects WHERE competition_id=? AND name=?",
                       (comp_id, name)).fetchone()
    if dup:
        raise ToolError("ALREADY_EXISTS", "同名项目已存在（编号 %s）" % dup["code"])
    nxt = 1
    codes = {r["code"] for r in db.rows(conn.execute(
        "SELECT code FROM projects WHERE competition_id=?", (comp_id,)))}
    while str(nxt) in codes:
        nxt += 1
    code = str(nxt)
    dances = ",".join(dict.fromkeys(x.strip() for x in re.split("[,，]", dances or "") if x.strip()))[:200]
    conn.execute("INSERT INTO projects(competition_id, code, name, dances, category, is_group, pform, note) "
                 "VALUES(?,?,?,?,?,?,?,?)",
                 (comp_id, code, name, dances, str(category or "")[:30], 1 if pform == "group" else 0, pform,
                  str(note or "")[:200]))
    conn.commit()
    return {"created": {"code": code, "name": name, "dances": dances, "pform": pform, "category": category}}


def tool_project_update(conn, comp_id, actor, code="", name=None, dances=None, pform=None, category=None, note=None):
    code = str(code).strip()   # projects.code 为 TEXT，模型可能传整数
    row = db.rowdict(conn.execute("SELECT * FROM projects WHERE competition_id=? AND code=?",
                                  (comp_id, str(code or ""))).fetchone())
    if not row:
        raise ToolError("NO_DATA", "项目不存在")
    sets, vals = [], []
    if name is not None:
        nm = str(name).strip()[:60]
        if not nm:
            raise ToolError("BAD_ARGS", "项目名称不能为空")
        dup = conn.execute("SELECT code FROM projects WHERE competition_id=? AND name=? AND code!=?",
                           (comp_id, nm, row["code"])).fetchone()
        if dup:
            raise ToolError("ALREADY_EXISTS", "同名项目已存在（编号 %s）" % dup["code"])
        sets.append("name=?"); vals.append(nm)
    if dances is not None:
        sets.append("dances=?"); vals.append(",".join(
            dict.fromkeys(x.strip() for x in re.split("[,，]", str(dances)) if x.strip()))[:200])
    if pform is not None:
        if pform not in ("single", "double", "group"):
            raise ToolError("BAD_ARGS", "参赛形式须为 single/double/group")
        sets.append("pform=?"); vals.append(pform)
        sets.append("is_group=?"); vals.append(1 if pform == "group" else 0)
    if category is not None:
        sets.append("category=?"); vals.append(str(category)[:30])
    if note is not None:
        sets.append("note=?"); vals.append(str(note)[:200])
    if not sets:
        raise ToolError("BAD_ARGS", "没有要修改的字段")
    conn.execute("UPDATE projects SET " + ",".join(sets) + " WHERE competition_id=? AND code=?",
                 vals + [comp_id, row["code"]])
    conn.commit()
    fresh = db.rowdict(conn.execute("SELECT code,name,dances,category,pform,note FROM projects "
                                    "WHERE competition_id=? AND code=?", (comp_id, row["code"])).fetchone())
    return {"updated": dict(fresh)}


def tool_project_delete(conn, comp_id, actor, code="", confirm=False):
    code = str(code).strip()
    if not confirm:
        raise ToolError("CONFIRM_REQUIRED", "删除项目不可撤销：将删除项目及其全部场次。请先向用户复述影响，确认后带 confirm=true 重新调用")
    row = db.rowdict(conn.execute("SELECT code,name FROM projects WHERE competition_id=? AND code=?",
                                  (comp_id, str(code or ""))).fetchone())
    if not row:
        raise ToolError("NO_DATA", "项目不存在")
    n_reg = conn.execute("SELECT COUNT(*) c FROM registrations WHERE competition_id=? AND "
                         "(projects=? OR projects LIKE ? OR projects LIKE ? OR projects LIKE ?)",
                         (comp_id, row["code"], row["code"] + ",%", "%," + row["code"], "%," + row["code"] + ",%")).fetchone()["c"]
    if n_reg:
        raise ToolError("HAS_REGISTRATIONS", "该项目已有 %d 条报名，不能删除（可改用 project_update 调整）" % n_reg)
    ev_ids = [r["id"] for r in db.rows(conn.execute(
        "SELECT id FROM events WHERE competition_id=? AND project_code=?", (comp_id, row["code"])))]
    for eid in ev_ids:
        if conn.execute("SELECT status FROM events WHERE id=?", (eid,)).fetchone()["status"] != "pending":
            raise ToolError("EVENT_STARTED", "该项目下有已开始的场次，不能删除")
    for eid in ev_ids:
        conn.execute("DELETE FROM event_competitors WHERE event_id=?", (eid,))
        conn.execute("DELETE FROM event_dances WHERE event_id=?", (eid,))
    conn.execute("DELETE FROM events WHERE competition_id=? AND project_code=?", (comp_id, row["code"]))
    conn.execute("DELETE FROM projects WHERE competition_id=? AND code=?", (comp_id, row["code"]))
    conn.commit()
    return {"deleted": dict(row), "events_removed": len(ev_ids)}


def tool_projects_batch_generate(conn, comp_id, actor, groups=None, name_tpl="", dances="", pform="single", note=""):
    groups = [str(x).strip()[:30] for x in (groups or []) if str(x).strip()]
    if not groups:
        raise ToolError("BAD_ARGS", "请提供组别列表 groups（如 [\"新人组\",\"标准组\"]）")
    if pform not in ("single", "double", "group"):
        raise ToolError("BAD_ARGS", "参赛形式须为 single/double/group")
    codes = {r["code"] for r in db.rows(conn.execute(
        "SELECT code FROM projects WHERE competition_id=?", (comp_id,)))}
    names = {r["name"] for r in db.rows(conn.execute(
        "SELECT name FROM projects WHERE competition_id=?", (comp_id,)))}
    dances_s = ",".join(dict.fromkeys(x.strip() for x in re.split("[,，]", dances or "") if x.strip()))[:200]
    dances_s = dances_s.replace("捷舞", "牛仔")   # R171p：Jive 规范中文名
    dance_list = [x.strip().replace("捷舞", "牛仔") for x in re.split("[,，]", dances or "") if x.strip()]
    created, skipped = [], []
    nxt = 1
    while str(nxt) in codes:
        nxt += 1
    tpl = str(name_tpl or "").strip()
    for grp in groups:
        # {舞种} 占位：按 dances 列表展开为 组别×舞种 组合；否则每组一项
        variants = dance_list if "{舞种}" in tpl else [None]
        for d in variants:
            name = tpl.replace("{组别}", grp)
            if d is not None:
                name = name.replace("{舞种}", d)
            name = name.strip()[:60] or (grp + (d or "") + "项目")
            if name in names:
                skipped.append({"name": name, "reason": "同名已存在"})
                continue
            while str(nxt) in codes:
                nxt += 1
            code = str(nxt); nxt += 1
            codes.add(code); names.add(name)
            conn.execute("INSERT INTO projects(competition_id, code, name, dances, category, is_group, pform, note) "
                         "VALUES(?,?,?,?,?,?,?,?)",
                         (comp_id, code, name, dances_s, grp, 1 if pform == "group" else 0, pform, str(note or "")[:200]))
            created.append({"code": code, "name": name, "pform": pform, "dances": dances_s})
    if not created:
        raise ToolError("ALREADY_EXISTS", "没有可生成的项目（全部同名跳过）")
    conn.commit()
    return {"created_n": len(created), "created": created[:40], "skipped_n": len(skipped)}


def tool_review_registrations(conn, comp_id, actor, ids=None, action="", confirm=False, review_note=""):
    if action not in ("approve", "reject", "pending"):
        raise ToolError("BAD_ARGS", "action 须为 approve/reject/pending")
    want = [int(x) for x in (ids or []) if str(x).isdigit()]
    if not want:
        raise ToolError("BAD_ARGS", "请提供报名条目 id 列表（可用 registrations_list status=pending 获取）")
    if not confirm:
        raise ToolError("CONFIRM_REQUIRED",
                        "批量%s 不可撤销：请先向用户复述将影响的条目（id 列表与数量）并取得同意，"
                        "然后带 confirm=true 重新调用" % action)
    qmarks = ",".join("?" * len(want))
    # R174f 取消中间态：approve 直落名单（imported）并同步编入；失败退回待审核
    st_map = {"approve": "imported", "reject": "rejected", "pending": "pending"}
    exists = {int(r["id"]) for r in db.rows(conn.execute(
        "SELECT id FROM registrations WHERE competition_id=? AND id IN (%s)" % qmarks, (comp_id, *want)))}
    missing = [x for x in want if int(x) not in exists]
    if missing:
        raise ToolError("NO_DATA",
                        "id %s 不存在于本赛事（请先用 registrations_list 获取当前待审 id，勿凭记忆编造 id）"
                        % ",".join(str(x) for x in missing))
    conn.execute("UPDATE registrations SET status=?, review_note=?, reviewed_at=datetime('now','localtime') "
                 "WHERE competition_id=? AND id IN ({0})".format(qmarks),
                 (st_map[action], str(review_note or "")[:200], comp_id) + tuple(want))
    conn.commit()
    out = {"action": action, "updated": len(want)}
    if action == "approve":
        from server.app import _convert_registrations_core
        rows = db.rows(conn.execute(
            "SELECT * FROM registrations WHERE competition_id=? AND id IN (%s) ORDER BY id" % qmarks,
            (comp_id, *want)))
        try:
            conv = _convert_registrations_core(conn, comp_id, rows)
            conn.commit()
            out["编入名单"] = {"条目": conv["entries"], "人数": conv["persons"], "名单行": conv["rows"],
                          "跳过": len(conv["skipped"])}
        except ValueError as e:
            conn.rollback()
            conn.execute("UPDATE registrations SET status='pending', "
                         "review_note=COALESCE(review_note,'')||?, reviewed_at=datetime('now','localtime') "
                         "WHERE competition_id=? AND id IN ({0})".format(qmarks),
                         ("｜自动编入失败，退回待审核：%s" % e, comp_id) + tuple(want))
            conn.commit()
            raise ToolError("CONVERT_FAILED", "已通过，但编入名单失败并退回待审核：%s" % e)
    return out


def tool_schedule_add(conn, comp_id, actor, code="", name="", project="", round_no=1, dances="", scoring_type="顺位法", roster=None):
    code = str(code).strip()
    project = str(project).strip()
    code, name, project = str(code or "").strip(), str(name or "").strip(), str(project or "").strip()
    if not (code and name and project):
        raise ToolError("BAD_ARGS", "code / name / project 必填")
    if conn.execute("SELECT 1 FROM events WHERE competition_id=? AND code=?", (comp_id, code)).fetchone():
        raise ToolError("ALREADY_EXISTS", "场次编号已存在: " + code)
    proj = conn.execute("SELECT code FROM projects WHERE competition_id=? AND code=?",
                        (comp_id, project)).fetchone()
    if not proj:
        raise ToolError("NO_DATA", "项目编号 %s 不存在（先 project_create 或用现有编号）" % project)
    dance_list = [x.strip() for x in re.split("[,，]", dances or "") if x.strip()]
    conn.execute("INSERT INTO events(competition_id, code, name, project_code, round, scoring_type, status) "
                 "VALUES(?,?,?,?,?,?,'pending')",
                 (comp_id, code, name, project, max(1, int(round_no or 1)), str(scoring_type)[:10]))
    eid = conn.execute("SELECT id FROM events WHERE competition_id=? AND code=?", (comp_id, code)).fetchone()["id"]
    ord_i = 0
    for dn in dance_list:
        ord_i += 1
        conn.execute("INSERT INTO event_dances(event_id, name, ord) VALUES(?,?,?)", (eid, dn, ord_i))
    for num in (roster or []):
        if str(num).strip():
            conn.execute("INSERT INTO event_competitors(event_id, competitor_number, checked_in) VALUES(?,?,0)",
                         (eid, str(num).strip()))
    conn.commit()
    return {"added": {"code": code, "name": name, "event_id": eid, "roster_n": len(roster or [])}}


def tool_schedule_update(conn, comp_id, actor, code="", name=None, dances=None, roster=None):
    ev = db.rowdict(conn.execute("SELECT * FROM events WHERE competition_id=? AND code=?",
                                 (comp_id, str(code or ""))).fetchone())
    if not ev:
        raise ToolError("NO_DATA", "场次不存在")
    if ev["status"] != "pending":
        raise ToolError("EVENT_STARTED", "该场次已开赛（%s），不能修改（如需调整请联系人工评估）" % ev["status"])
    sets, vals = [], []
    if name is not None:
        sets.append("name=?"); vals.append(str(name).strip()[:80])
    if dances is not None:
        dl = [x.strip() for x in re.split("[,，]", str(dances)) if x.strip()]
        sets.append("dances=?"); vals.append(",".join(dl))
        conn.execute("DELETE FROM event_dances WHERE event_id=?", (ev["id"],))
        for i, dn in enumerate(dl, 1):
            conn.execute("INSERT INTO event_dances(event_id, name, ord) VALUES(?,?,?)", (ev["id"], dn, i))
    if roster is not None:
        nums = [str(x).strip() for x in (roster or []) if str(x).strip()]
        known = {r["number"] for r in db.rows(conn.execute(
            "SELECT number FROM competitors WHERE competition_id=?", (comp_id,)))}
        bad = [n for n in nums if n not in known]
        if bad:
            raise ToolError("BAD_ARGS", "背号不在选手库: %s" % ",".join(bad[:8]))
        conn.execute("DELETE FROM event_competitors WHERE event_id=?", (ev["id"],))
        for n in nums:
            conn.execute("INSERT INTO event_competitors(event_id, competitor_number, checked_in) VALUES(?,?,0)",
                         (ev["id"], n))
        sets.append("run_seq=run_seq"); vals.append(0)   # 无字段变化时保持语句合法
    if not sets:
        raise ToolError("BAD_ARGS", "没有要修改的字段")
    conn.execute("UPDATE events SET " + ",".join(sets) + " WHERE id=?", vals + [ev["id"]])
    conn.commit()
    return {"updated": {"code": ev["code"], "name": name or ev["name"],
                        "roster_n": len(roster or []) if roster is not None else None}}


def tool_schedule_delete(conn, comp_id, actor, code="", confirm=False):
    if not confirm:
        raise ToolError("CONFIRM_REQUIRED", "删除场次不可撤销：请先向用户复述场次名称与名单规模，确认后带 confirm=true 重调")
    ev = db.rowdict(conn.execute("SELECT id, code, name, status FROM events WHERE competition_id=? AND code=?",
                                 (comp_id, str(code or ""))).fetchone())
    if not ev:
        raise ToolError("NO_DATA", "场次不存在")
    if ev["status"] != "pending":
        raise ToolError("EVENT_STARTED", "场次已开赛（%s），不能删除" % ev["status"])
    conn.execute("DELETE FROM event_competitors WHERE event_id=?", (ev["id"],))
    conn.execute("DELETE FROM event_dances WHERE event_id=?", (ev["id"],))
    conn.execute("DELETE FROM events WHERE id=?", (ev["id"],))
    conn.commit()
    return {"deleted": {"code": ev["code"], "name": ev["name"]}}


def tool_schedule_generate(conn, comp_id, actor, project="", replace=False):
    project = str(project).strip()   # R171j：模型常传整数编号，projects.code 为 TEXT——先归一
    if not project:
        raise ToolError("BAD_ARGS", "请提供项目编号 project")
    if not conn.execute("SELECT 1 FROM projects WHERE competition_id=? AND code=?",
                        (comp_id, project)).fetchone():
        raise ToolError("NO_DATA", "项目不存在")
    from server import app as app_module
    n = app_module._auto_schedule(conn, comp_id, replace=bool(replace))
    if not n:
        raise ToolError("NO_DATA", "生成失败：该项目可能没有可参赛名单（先完成报名编入）")
    evs = db.rows(conn.execute(
        "SELECT code, name, round, status FROM events WHERE competition_id=? AND project_code=? ORDER BY round",
        (comp_id, project)))
    return {"generated_events_n": n, "events": [dict(e) for e in evs]}


def tool_settings_get(conn, comp_id, actor):
    c = db.rowdict(conn.execute("SELECT reg_open, reg_modes, reg_note, reg_max_projects, reg_max_unit_entries, reg_ind_fields "
                                "FROM competitions WHERE id=?", (comp_id,)).fetchone())
    if not c:
        raise ToolError("NO_DATA", "赛事不存在")
    out = dict(c)
    try:
        out["reg_ind_fields"] = json.loads(out.get("reg_ind_fields") or "{}")
    except (ValueError, TypeError):
        out["reg_ind_fields"] = {}
    return out


def tool_settings_update(conn, comp_id, actor, reg_open=None, reg_modes=None, reg_note=None,
                         reg_max_projects=None, reg_max_unit_entries=None, reg_ind_fields=None):
    sets, vals = [], []
    if reg_open is not None:
        sets.append("reg_open=?"); vals.append(1 if reg_open else 0)
    if reg_modes is not None:
        modes = str(reg_modes)
        if modes not in ("individual", "unit", "individual,unit", "unit,individual"):
            raise ToolError("BAD_ARGS", "reg_modes 须为 individual / unit / individual,unit")
        sets.append("reg_modes=?"); vals.append(modes)
    if reg_note is not None:
        sets.append("reg_note=?"); vals.append(str(reg_note)[:500])
    if reg_max_projects is not None:
        sets.append("reg_max_projects=?"); vals.append(max(0, int(reg_max_projects)))
    if reg_max_unit_entries is not None:
        sets.append("reg_max_unit_entries=?"); vals.append(max(0, int(reg_max_unit_entries)))
    if reg_ind_fields is not None:
        # R172 个人报名选手字段：性别/单位可调 required|optional|hidden（姓名/电话恒必填）
        cur = tool_settings_get(conn, comp_id, actor).get("reg_ind_fields") or {}
        fields = {"gender": cur.get("gender") or "required", "unit": cur.get("unit") or "optional"}
        src = reg_ind_fields if isinstance(reg_ind_fields, dict) else {}
        for k in ("gender", "unit"):
            v = str(src.get(k) or "").strip()
            if v in ("required", "optional", "hidden"):
                fields[k] = v
        sets.append("reg_ind_fields=?"); vals.append(json.dumps(fields, ensure_ascii=False))
    if not sets:
        raise ToolError("BAD_ARGS", "没有要修改的设置项")
    conn.execute("UPDATE competitions SET " + ",".join(sets) + " WHERE id=?", vals + [comp_id])
    conn.commit()
    out = tool_settings_get(conn, comp_id, actor)
    if reg_open:
        # R171h：开放报名即附公开报名页链接——模型可直接告知选手/领队
        out["报名链接"] = "/competitions/%d/register" % comp_id
    return out


def tool_convert_registrations(conn, comp_id, actor):
    from server.app import _convert_registrations_core
    rows = db.rows(conn.execute(
        "SELECT * FROM registrations WHERE competition_id=? AND status='approved' ORDER BY id",
        (comp_id,)))
    if not rows:
        raise ToolError("NO_DATA", "没有待转化的「已通过」报名——先审核通过再编入")
    result = _convert_registrations_core(conn, comp_id, rows)
    return {"编入报名条目": result["entries"], "生成正式名单行": result["rows"],
            "分配背号": result["numbers"][:20], "跳过": len(result["skipped"])}


def tool_competitions_list(conn, comp_id, actor):
    """总管理员：列出全部赛事（含封存/未激活），标注当前会话所在赛事。"""
    out = []
    for c in db.rows(conn.execute(
            "SELECT id, name, date, location, active, setup_done FROM competitions ORDER BY id DESC")):
        cid = c["id"]
        sealed = bool(conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='trigger' AND name LIKE ? LIMIT 1",
            ("seal%d_%%" % cid,)).fetchone())
        n_reg = conn.execute("SELECT COUNT(*) c FROM registrations WHERE competition_id=?", (cid,)).fetchone()["c"]
        n_proj = conn.execute("SELECT COUNT(*) c FROM projects WHERE competition_id=?", (cid,)).fetchone()["c"]
        out.append({"id": cid, "name": c["name"], "date": c["date"] or "", "location": c["location"] or "",
                    "公开激活": bool(c["active"]), "已封存归档": sealed,
                    "筹备完成": bool(c["setup_done"]), "项目数": n_proj, "报名数": n_reg})
    return {"count": len(out), "items": out[:50]}


def tool_competition_delete(conn, comp_id, actor, cid=0, confirm=False):
    """总管理员：删除赛事及全部从属数据（报名/名单/评分/账号），不可恢复。"""
    cid = int(cid or 0)
    if not cid:
        raise ToolError("BAD_ARGS", "请提供赛事 id（可用 competitions_list 获取）")
    row = db.rowdict(conn.execute(
        "SELECT id, name, active FROM competitions WHERE id=?", (cid,)).fetchone())
    if not row:
        raise ToolError("NO_DATA", "赛事不存在: id=%d（可用 competitions_list 获取真实 id）" % cid)
    if not confirm:
        n_reg = conn.execute("SELECT COUNT(*) c FROM registrations WHERE competition_id=?", (cid,)).fetchone()["c"]
        n_proj = conn.execute("SELECT COUNT(*) c FROM projects WHERE competition_id=?", (cid,)).fetchone()["c"]
        raise ToolError("CONFIRM_REQUIRED",
                        "即将删除赛事「%s」(id=%d) 及其 %d 个项目、%d 条报名、名单/评分/管理员账号——"
                        "不可恢复。确认后带 confirm=true 重新调用"
                        % (row["name"], cid, n_proj, n_reg))
    from server.app import _delete_competition_cascade
    _delete_competition_cascade(conn, cid)
    return {"deleted": cid, "name": row["name"]}


def tool_competition_activate(conn, comp_id, actor, cid=0, confirm=False):
    """总管理员：切换/设置赛事公开激活状态（active=1 进入公开入口；active=0 撤下）。"""
    cid = int(cid or 0)
    if not cid:
        raise ToolError("BAD_ARGS", "请提供赛事 id（可用 competitions_list 获取）")
    row = db.rowdict(conn.execute("SELECT id, name, active FROM competitions WHERE id=?", (cid,)).fetchone())
    if not row:
        raise ToolError("NO_DATA", "赛事不存在: id=%d（可用 competitions_list 获取真实 id）" % cid)
    if not confirm:
        verb = "撤下公开入口" if row["active"] else "加入公开入口"
        raise ToolError("CONFIRM_REQUIRED",
                        "即将把赛事「%s」(id=%d)%s，不可自动撤销公开链接。确认后带 confirm=true 重新调用"
                        % (row["name"], cid, verb))
    conn.execute("UPDATE competitions SET active=? WHERE id=?", (0 if row["active"] else 1, cid))
    conn.commit()
    return {"cid": cid, "name": row["name"], "active": not row["active"]}


def tool_create_competition(conn, comp_id, actor, name="", date="", location="",
                            admin_username="", admin_password=""):
    name = str(name or "").strip()[:80]
    admin_username = str(admin_username or "").strip()
    admin_password = str(admin_password or "")
    if not name:
        raise ToolError("BAD_ARGS", "赛事名称必填")
    if not admin_username or len(admin_password) < 6:
        raise ToolError("BAD_ARGS", "管理员用户名与口令（≥6 位）必填")
    from server.app import _hash_pw
    cur = conn.execute("INSERT INTO competitions(name, date, location, active) VALUES(?,?,?,1)",
                       (name, str(date or ""), str(location or "")))
    new_cid = cur.lastrowid
    conn.execute("INSERT INTO users(username, pw_hash, pw_plain, role, display_name, comp_id, active) "
                 "VALUES(?,?,?,?,?,?,1)",
                 (admin_username, _hash_pw(admin_password), admin_password, "compadmin",
                  name[:20] + "管理员", new_cid))
    conn.commit()
    return {"competition_id": new_cid, "name": name, "date": date, "location": location,
            "admin_username": admin_username, "admin_password": admin_password,
            "login_url": "/competitions/%d/login?role=admin" % new_cid,
            "报名页": "/competitions/%d/register（完成设项并开放报名后生效）" % new_cid,
            "activated": True}


def tool_import_judges(conn, comp_id, actor, names=None):
    from server.app import _natural_key
    name_list = [str(x).strip() for x in (names or []) if str(x).strip()]
    if not name_list:
        raise ToolError("BAD_ARGS", "请提供裁判姓名列表")
    seq = conn.execute("SELECT COUNT(*) c FROM judges WHERE competition_id=?", (comp_id,)).fetchone()["c"]
    added = []
    for nm in name_list:
        seq += 1
        code = "J{0}".format(seq)
        conn.execute("INSERT INTO judges(competition_id, code, name) VALUES(?,?,?)", (comp_id, code, nm))
        added.append({"code": code, "name": nm})
    conn.commit()
    return {"added_n": len(added), "judges": added}


def tool_create_user(conn, comp_id, actor, username="", password="", role="marshal", display_name=""):
    username = str(username or "").strip()
    password = str(password or "")
    role = str(role or "marshal").strip()
    if role not in ("marshal", "host", "printer", "compadmin"):
        raise ToolError("BAD_ARGS", "role 须为 marshal/host/printer/compadmin")
    if not username or len(password) < 6:
        raise ToolError("BAD_ARGS", "用户名与口令（≥6 位）必填")
    from server.app import _hash_pw
    dup = conn.execute("SELECT 1 FROM users WHERE username=? COLLATE NOCASE", (username,)).fetchone()
    if dup:
        raise ToolError("ALREADY_EXISTS", "用户名已存在: " + username)
    cid = comp_id if role in ("marshal", "host", "printer") else None
    if role == "compadmin":
        cid = comp_id
    conn.execute("INSERT INTO users(username, pw_hash, pw_plain, role, display_name, comp_id, active) "
                 "VALUES(?,?,?,?,?,?,1)",
                 (username, _hash_pw(password), password, role,
                  str(display_name or "").strip()[:30], cid))
    conn.commit()
    return {"created": {"username": username, "role": role, "display_name": display_name or username}}


# ---------------------------------------------------------------- 注册表

def _reg_tools():
    return [
        # (name, skill, write, need_confirm, fn, schema, description, guideline)
        ("comp_snapshot", "overview", False, False, tool_comp_snapshot, {}, "当前赛事全量快照（名称/状态/项目数/报名分布/冲突数/场次分布）", ""),
        ("reg_stats", "registration", False, False, tool_reg_stats, {}, "报名统计（总量/待审/通过/拒绝）。无参数", "用户问报名数量或审核进度时，先用 reg_stats 取实测数字再回答"),
        ("registrations_list", "registration", False, False, tool_registrations_list,
         {"type": "object", "properties": {"status": {"type": "string", "description": "pending/approved/rejected/imported，默认 pending"},
                                            "limit": {"type": "integer", "description": "返回条数上限，默认 50"}},
          "required": []}, "列出报名条目（含 id，审核前用它取 id 列表）", ""),
        ("conflicts_list", "registration", False, False, tool_conflicts_list, {}, "列出当前赛事全部报名冲突（分组与双方）", ""),
        ("review_registrations", "registration", True, True, tool_review_registrations,
         {"type": "object", "properties": {"ids": {"type": "array", "items": {"type": "integer"}, "description": "报名条目 id 列表"},
                                            "action": {"type": "string", "description": "approve / reject / pending"},
                                            "confirm": {"type": "boolean", "description": "取得用户同意后 true"},
                                            "review_note": {"type": "string", "description": "审核备注（可空）"}},
          "required": ["ids", "action"]}, "批量审核报名条目（写操作，需 confirm）",
         "review_registrations 是写操作：先用 registrations_list 取 id，向用户复述影响并取得同意后，再以 confirm=true 调用"),
        ("schedule_structure", "schedule", False, False, tool_schedule_structure, {}, "全场次结构（项目/轮次/制式/状态/名单数）", ""),
        ("runboard_status", "overview", False, False, tool_runboard_status, {}, "比赛日执行总览（场序/状态/检录比）", ""),
        ("team_standings", "overview", False, False, tool_team_standings, {}, "团体总分榜（前 10 名单位）", ""),
        ("roster_lookup", "overview", False, False, tool_roster_lookup,
         {"type": "object", "properties": {"query": {"type": "string", "description": "背号或姓名关键词"}},
          "required": ["query"]}, "按背号/姓名模糊查选手与报项", ""),
        ("prep_checklist", "overview", False, False, tool_prep_checklist, {}, "筹备完成度体检（快照 + 缺口清单）", ""),
        ("project_create", "project-mgmt", True, False, tool_project_create,
         {"type": "object", "properties": {"name": {"type": "string", "description": "项目名称"},
                                            "dances": {"type": "string", "description": "舞种，逗号分隔"},
                                            "pform": {"type": "string", "description": "single/double/group"},
                                            "category": {"type": "string", "description": "组别/类别（可空）"},
                                            "note": {"type": "string", "description": "说明（可空）"}},
          "required": ["name", "pform"]}, "创建单个项目（写操作）", ""),
        ("project_update", "project-mgmt", True, False, tool_project_update,
         {"type": "object", "properties": {"code": {"type": "string", "description": "项目编号"},
                                            "name": {"type": "string"}, "dances": {"type": "string"},
                                            "pform": {"type": "string"}, "category": {"type": "string"},
                                            "note": {"type": "string"}},
          "required": ["code"]}, "修改项目画像（写操作，仅传要改的字段）", ""),
        ("project_delete", "project-mgmt", True, True, tool_project_delete,
         {"type": "object", "properties": {"code": {"type": "string", "description": "项目编号"},
                                            "confirm": {"type": "boolean", "description": "取得用户同意后 true"}},
          "required": ["code"]}, "删除无报名且未开赛的项目（写操作，需 confirm）",
         "project_delete 是写操作：先向用户复述将删除的项目与场次，取得同意后以 confirm=true 调用"),
        ("projects_batch_generate", "project-mgmt", True, False, tool_projects_batch_generate,
         {"type": "object", "properties": {"groups": {"type": "array", "items": {"type": "string"}, "description": "组别列表，如 [\"新人组\",\"标准组\"]"},
                                            "name_tpl": {"type": "string", "description": "名称模板，可含 {组别} 与 {舞种} 占位（含 {舞种} 时按 dances 展开为组别×舞种），如 \"{组别}{舞种}单项\""},
                                            "dances": {"type": "string", "description": "舞种，逗号分隔"},
                                            "pform": {"type": "string", "description": "single/double/group"},
                                            "note": {"type": "string"}},
          "required": ["groups", "name_tpl", "pform"]}, "组别 × 模板批量生成项目（写操作）",
         "projects_batch_generate 是写操作：生成前先向用户复述将生成的组合清单"),
        ("schedule_add", "schedule", True, False, tool_schedule_add,
         {"type": "object", "properties": {"code": {"type": "string", "description": "场次编号（唯一）"},
                                            "name": {"type": "string", "description": "场次名称"},
                                            "project": {"type": "string", "description": "项目编号"},
                                            "round_no": {"type": "integer", "description": "轮次，默认 1"},
                                            "dances": {"type": "string", "description": "舞种，逗号分隔"},
                                            "scoring_type": {"type": "string", "description": "顺位法/Mark制/评分制"},
                                            "roster": {"type": "array", "items": {"type": "string"}, "description": "上场背号列表（可空）"}},
          "required": ["code", "name", "project"]}, "新增场次（写操作）", ""),
        ("schedule_update", "schedule", True, False, tool_schedule_update,
         {"type": "object", "properties": {"code": {"type": "string", "description": "场次编号"},
                                            "name": {"type": "string"}, "dances": {"type": "string"},
                                            "roster": {"type": "array", "items": {"type": "string"}}},
          "required": ["code"]}, "修改未开赛场次（写操作）", ""),
        ("schedule_delete", "schedule", True, True, tool_schedule_delete,
         {"type": "object", "properties": {"code": {"type": "string"}, "confirm": {"type": "boolean"}},
          "required": ["code"]}, "删除未开赛场次（写操作，需 confirm）",
         "schedule_delete 是写操作：先向用户复述场次与名单规模，取得同意后以 confirm=true 调用"),
        ("schedule_generate", "schedule", True, False, tool_schedule_generate,
         {"type": "object", "properties": {"project": {"type": "string", "description": "项目编号"},
                                            "replace": {"type": "boolean", "description": "重生成时替换既有结构"}},
          "required": ["project"]}, "按项目报名生成默认赛程（写操作）", ""),
        ("settings_get", "settings", False, False, tool_settings_get, {}, "读取报名设置（开放/模式/限报/说明）", ""),
        ("settings_update", "settings", True, False, tool_settings_update,
         {"type": "object", "properties": {"reg_open": {"type": "boolean", "description": "是否开放报名"},
                                            "reg_modes": {"type": "string", "description": "individual / unit / individual,unit"},
                                            "reg_note": {"type": "string", "description": "报名说明"},
                                            "reg_max_projects": {"type": "integer", "description": "每人限报项目数"},
                                            "reg_max_unit_entries": {"type": "integer", "description": "单位报名上限"},
                                            "reg_ind_fields": {"type": "object", "description": "个人报名选手字段配置 {gender: required|optional|hidden, unit: ...}；姓名/电话恒必填"}},
          "required": []}, "修改报名设置（写操作，仅传要改的字段）", ""),
        ("convert_registrations", "registration", True, False, tool_convert_registrations,
         {"type": "object", "properties": {}}, "将全部已通过报名按一人一号编入正式名单（写操作，自动去重，幂等）",
         "convert_registrations 是写操作：先向用户复述将编入的报名数量，取得同意后调用。无需参数（自动取全部已通过条目）"),
       ("import_judges", "overview", True, False, tool_import_judges,
         {"type": "object", "properties": {"names": {"type": "array", "items": {"type": "string"}, "description": "裁判姓名列表，按顺位排列"}},
          "required": ["names"]}, "批量导入裁判（写操作，编号自动分配 J1…Jn）", ""),
        ("create_user", "settings", True, False, tool_create_user,
         {"type": "object", "properties": {"username": {"type": "string", "description": "用户名（登录用，唯一）"},
                                            "password": {"type": "string", "description": "初始口令（≥6 位）"},
                                            "role": {"type": "string", "description": "marshal / host / printer / compadmin"},
                                            "display_name": {"type": "string", "description": "显示名（检录署名用，可空）"}},
          "required": ["username", "password", "role"]}, "创建工作人员账号（写操作）",
         "create_user 是写操作：创建前向用户复述账号信息并取得同意"),
    ]


_ROUTER_TOOL = {
    "name": "select_playbook", "skill": "_router", "write": False, "confirm": False,
    "fn": None, "description": "判断用户意图后选择且仅选择一套剧本；调用后获得该剧本要点与数据工具。"
    "可选：setup-projects / registration-review / schedule-plan / registration-settings / prep-status",
    "schema": {"type": "object", "properties": {"playbook": {"type": "string", "description": "剧本名"}},
               "required": ["playbook"]},
    "guideline": "任何数据查询或修改，先 select_playbook 选对剧本；闲聊/问候不调用",
}
_GLOBAL_CREATE_COMP = {
    "name": "create_competition", "skill": "_global", "write": True, "confirm": False,
    "fn": tool_create_competition, "total_admin_only": True,
    "description": "创建赛事并生成赛事管理员账号（仅总管理员）",
    "schema": {"type": "object", "properties": {"name": {"type": "string", "description": "赛事名称"},
                                               "date": {"type": "string", "description": "日期（可空）"},
                                               "location": {"type": "string", "description": "地点（可空）"},
                                               "admin_username": {"type": "string", "description": "赛事管理员用户名"},
                                               "admin_password": {"type": "string", "description": "初始口令（≥6位）"}},
              "required": ["name", "admin_username", "admin_password"]},
    "guideline": "create_competition 仅总管理员可用：创建后自动激活并返回登录入口。请先向用户复述赛事名称与管理员账号信息并取得确认",
}
_GLOBAL_COMP_MGMT = [
    {"name": "competitions_list", "skill": "_global", "write": False, "confirm": False,
     "fn": tool_competitions_list, "total_admin_only": True,
     "description": "列出全部赛事（含未激活/封存归档）及各赛事项目数报名数（仅总管理员）",
     "schema": {"type": "object", "properties": {}},
     "guideline": "用户提到「哪场比赛/赛事列表/切换赛事」时先 competitions_list 拿真实 id"},
    {"name": "competition_delete", "skill": "_global", "write": True, "confirm": True,
     "fn": tool_competition_delete, "total_admin_only": True,
     "description": "删除赛事及全部从属数据（报名/名单/评分/管理员账号），不可恢复（仅总管理员）",
     "schema": {"type": "object", "properties": {"cid": {"type": "integer", "description": "赛事 id"},
                                               "confirm": {"type": "boolean", "description": "确认执行"}},
              "required": ["cid"]},
     "guideline": "competition_delete 不可恢复：先复述赛事名称与数据规模取得确认，再带 confirm=true 调用"},
    {"name": "competition_activate", "skill": "_global", "write": True, "confirm": True,
     "fn": tool_competition_activate, "total_admin_only": True,
     "description": "切换赛事的公开激活状态（加入/撤下公开入口；仅总管理员）",
     "schema": {"type": "object", "properties": {"cid": {"type": "integer", "description": "赛事 id"},
                                               "confirm": {"type": "boolean", "description": "确认执行"}},
              "required": ["cid"]},
     "guideline": "competition_activate 仅改公开入口可见性；需要在该赛事内做筹备操作时，"
                  "请引导用户在「赛事管理」页点击赛事名进入（会话随之切换到该赛事上下文）"},
]
TOOLS = [_ROUTER_TOOL, _GLOBAL_CREATE_COMP] + _GLOBAL_COMP_MGMT + [
    {"name": n, "skill": sk, "write": w, "confirm": c, "fn": fn, "schema": sc, "description": d, "guideline": g}
    for (n, sk, w, c, fn, sc, d, g) in _reg_tools()
]
TOOLS_BY_NAME = {t["name"]: t for t in TOOLS}


def dispatch_tool(name, args, comp_id, actor, audit_fn=None, ip="", is_total_admin=True):
    """工具分发：comp_id 钳制注入 + 类型化信封 + 审计。返回（含 activate/guide 的路由工具特判）。"""
    if name == "select_playbook":
        from .catalog import playbook_activation
        act = playbook_activation(str((args or {}).get("playbook", "")))
        if not act:
            return {"ok": False, "error": {"code": "NO_DATA",
                    "message": "剧本不存在，可选：create-competition / setup-projects / registration-review / schedule-plan / registration-settings / prep-status"}}
        return {"ok": True, "data": {"playbook": act["name"], "要点": act["guide"]},
                "guide": act["guide"], "activate": act["tool_names"]}
    t = TOOLS_BY_NAME.get(name)
    if not t:
        return {"ok": False, "error": {"code": "NOT_FOUND", "message": "工具不存在: %s" % name}}
    if t.get("total_admin_only") and not is_total_admin:
        return {"ok": False, "error": {"code": "FORBIDDEN", "message": "仅总管理员可用该工具"}}
    raw = dict(args or {})
    # R171d 防循环：同 (comp, actor, 工具, 参数) 60 秒内重复调用直接拒绝——
    # 模型偶发在同一任务上循环重试同一工具，靠这个立即反馈打断循环。
    import time as _t
    global _TOOL_CALL_MEMO
    try:
        _TOOL_CALL_MEMO
    except NameError:
        _TOOL_CALL_MEMO = {}
    key = (comp_id, actor, name, json.dumps(raw, ensure_ascii=False, sort_keys=True)[:400])
    now = _t.time()
    for k in [k for k, v in _TOOL_CALL_MEMO.items() if now - v > 60]:
        _TOOL_CALL_MEMO.pop(k, None)
    # 仅写工具去重（读工具重复查询合法：数据会变化）——此处位于 try 外，直接返回信封
    if t.get("write") and _TOOL_CALL_MEMO.get(key):
        return {"ok": False, "error": {"code": "DUP_CALL",
                "message": "相同参数的写操作刚刚执行过（实测），请勿重复调用；请基于已有结果继续或向用户汇报"}}
    _TOOL_CALL_MEMO[key] = now
    args = {k: v for k, v in raw.items() if k in (t["schema"].get("properties") or {})}
    if t["confirm"]:
        args.setdefault("confirm", bool(raw.get("confirm")))   # confirm 不受 schema 声明限制
    conn = db.get_db()
    try:
        data = t["fn"](conn, comp_id, actor, **args)
    except ToolError as e:
        out = {"ok": False, "error": {"code": e.code, "message": e.message}}
    except Exception as e:   # DB 约束/环境异常等兜底：给模型可读错误而非 HTTP 500
        out = {"ok": False, "error": {"code": "TOOL_ERROR",
               "message": str(e)[:200] or type(e).__name__}}
    else:
        out = {"ok": True, "data": data}
        out["truncated"] = False
    if t["write"] and audit_fn:
        audit_fn("AI助手·" + actor, "ai_tool_" + name, "comp:%d" % comp_id,
                 json.dumps(args, ensure_ascii=False)[:300], ip)
    return out
