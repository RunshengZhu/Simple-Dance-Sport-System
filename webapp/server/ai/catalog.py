#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""四层数据层：playbook / skill 装载与激活、Router、路由工具语义。

目录约定（随包分发，改文件重启服务生效）：
  ai/playbooks/_index.md + *.md   剧本（YAML 头：name/pages/skills/max_steps）
  ai/skills/*/SKILL.md            技能（YAML 头：name/description；正文为要点）
Router：触发词 + 当前页加权 → 选定一套剧本（纯代码，不调模型）。
"""
import os
import re

from . import tools as tools_mod

_DIR = os.path.dirname(os.path.abspath(__file__))
_FRONT = re.compile(r"^---\s*\n(.*?)\n---\s*\n(.*)$", re.S)


def _parse_md(text):
    m = _FRONT.match(text.strip())
    if not m:
        return {}, text.strip()
    meta = {}
    for line in m.group(1).splitlines():
        if ":" in line:
            k, v = line.split(":", 1)
            meta[k.strip()] = v.strip()
    return meta, m.group(2).strip()


def _list_of(v):
    if isinstance(v, list):
        return [str(x).strip() for x in v if str(x).strip()]
    # 索引表用空格分隔、剧本头用 [a, b] / 逗号——统一按空白+逗号+括号切分
    return [x.strip() for x in re.split(r"[,\[\]\s|]+", str(v or "")) if x.strip()]


def _load_playbooks():
    out = {}
    idx = os.path.join(_DIR, "playbooks")
    for fn in sorted(os.listdir(idx)):
        if not fn.endswith(".md") or fn.startswith("_"):
            continue
        meta, body = _parse_md(open(os.path.join(idx, fn), encoding="utf-8").read())
        if meta.get("name"):
            out[meta["name"]] = {
                "name": meta["name"],
                "pages": _list_of(meta.get("pages")),
                "skills": _list_of(meta.get("skills")),
                "max_steps": int(meta.get("max_steps") or 6),
                "triggers": _list_of(meta.get("triggers")) or _triggers_from_index(meta["name"]),
                "duty": meta.get("适用") or meta.get("description") or "",
                "body": body,
                "file": fn,
            }
    return out


def _triggers_from_index(name):
    """从 _index.md 表格补触发词（剧本文件未写 triggers 时）。"""
    try:
        text = open(os.path.join(_DIR, "playbooks", "_index.md"), encoding="utf-8").read()
        for line in text.splitlines():
            cells = [c.strip() for c in line.split("|")]
            if len(cells) > 2 and cells[1] == name:
                return _list_of(cells[2])
    except OSError:
        pass
    return []


def _load_skills():
    out = {}
    root = os.path.join(_DIR, "skills")
    for d in sorted(os.listdir(root)):
        f = os.path.join(root, d, "SKILL.md")
        if os.path.isfile(f):
            meta, body = _parse_md(open(f, encoding="utf-8").read())
            out[meta.get("name") or d] = {"name": meta.get("name") or d,
                                          "description": meta.get("description", ""), "body": body}
    return out


_PLAYBOOKS = _load_playbooks()
_SKILLS = _load_skills()


def route_playbook(message, page=""):
    """触发词 + 当前页加权 → 剧本名（未命中落 general 无剧本时的 prep-status 兜底再兜底 general）。"""
    msg = (message or "").lower()
    scored = []
    for name, pb in _PLAYBOOKS.items():
        score = 0
        for t in pb["triggers"]:
            if t.lower() in msg:
                score += 2
        if page and page in pb["pages"]:
            score += 1
        if score:
            scored.append((score, name))
    if not scored:
        return "prep-status" if ("筹备" in msg or page in _PLAYBOOKS.get("prep-status", {}).get("pages", [])) else ""
    scored.sort(reverse=True)
    return scored[0][1]


def playbook_activation(name, is_total_admin=True):
    """剧本激活：guide = 剧本正文 + 各技能正文；tool_names = 技能工具并集（含 router 工具）。"""
    pb = _PLAYBOOKS.get(name)
    if not pb:
        return None
    guide_parts = [pb["body"]]
    tool_names = ["select_playbook"]
    for sk in pb["skills"]:
        if sk == "_global":
            # 全局技能：直接取 total_admin_only 标记的工具
            for t in tools_mod.TOOLS:
                if t.get("total_admin_only") and t["name"] not in tool_names:
                    if is_total_admin:
                        tool_names.append(t["name"])
            continue
        meta = _SKILLS.get(sk)
        if not meta:
            continue
        if meta["body"]:
            guide_parts.append("【%s：%s】\n%s" % (sk, meta["description"], meta["body"]))
        for t in tools_mod.TOOLS:
            if t["skill"] == sk and t["name"] not in tool_names:
                if t.get("total_admin_only") and not is_total_admin:
                    continue
                tool_names.append(t["name"])
    return {"name": name, "guide": "\n\n".join(guide_parts), "tool_names": tool_names,
            "max_steps": pb["max_steps"]}


def _load_playbooks():
    out = {}
    idx = os.path.join(_DIR, "playbooks")
    for fn in sorted(os.listdir(idx)):
        if not fn.endswith(".md") or fn.startswith("_"):
            continue
        meta, body = _parse_md(open(os.path.join(idx, fn), encoding="utf-8").read())
        if meta.get("name"):
            out[meta["name"]] = {
                "name": meta["name"],
                "pages": _list_of(meta.get("pages")),
                "skills": _list_of(meta.get("skills")),
                "max_steps": int(meta.get("max_steps") or 6),
                "triggers": _list_of(meta.get("triggers")) or _triggers_from_index(meta["name"]),
                "duty": meta.get("适用") or meta.get("description") or "",
                "body": body,
                "file": fn,
            }
    return out


_PLAYBOOKS = _load_playbooks()


def router_skill_text(is_total_admin=True):
    """唯一的 router skill（会话 system 主体）：基线人设 + 剧本索引 + 规则。"""
    lines = [
        "你是体育舞蹈赛事筹备助手，服务对象是赛事管理员。当前赛事与管理员身份由系统注入，"
        "你只能查看与修改当前赛事的数据。",
        "",
        "## 工作方式",
        "1. 有明确数据操作时直接调用对应工具完成；不确定步骤要点或多步任务可先调 select_playbook "
        "获取该类任务的操作要点（一次只选一套）。",
        "2. 所有数据结论必须来自工具返回并在关键数字后标注「实测」；查不到显式说明，不要编造。",
        "3. 修改类操作（写工具）执行前必须向用户复述影响；需要 confirm 的工具先取得用户同意。",
        "4. 闲聊、问候、系统外问题：直接简要回答并说明你能做什么。",
        "5. 创建赛事（总管理员）：先向用户复述赛事名称/日期/地点与账号影响，取得确认后直接调用 "
        "create_competition 工具完成创建并回复登录地址；不要让用户去界面手工创建。",
        "",
        "## 可选剧本",
    ]
    for name, pb in _PLAYBOOKS.items():
        lines.append("- %s：%s（触发：%s）" % (name, pb["duty"] or name, "、".join(pb["triggers"][:6]) or "—"))
    if is_total_admin:
        lines.append("- create-competition：创建一场新赛事并生成赛事管理员账号（触发：创建赛事 建赛 新比赛）")
    lines.append("")
    lines.append("你当前能用的工具在每次请求的工具声明里；未声明的工具不可凭空调用。")
    return "\n".join(lines)


def skill_catalog_for_sidecar():
    """sidecar 工具目录：name/label/description/schema/guideline（label 取 description 前 24 字）。"""
    return [{"name": t["name"], "label": t["description"][:24],
             "description": t["description"], "schema": t["schema"], "guideline": t["guideline"]}
            for t in tools_mod.TOOLS]


def session_max_steps(name):
    return _PLAYBOOKS.get(name, {}).get("max_steps", 6)
