#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""体育舞蹈赛事评分系统 · 服务版（M1~M5）。FastAPI + Jinja2 + SQLite WAL + SSE，端口 8321。"""

import asyncio
import base64
import csv
import io
import json
import hashlib
import hmac
import mimetypes
import os
import random
import re
import secrets
import shutil
import sqlite3
import urllib.parse
import sys
import time
import uuid

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from fastapi import FastAPI, Request, HTTPException
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse, PlainTextResponse, Response, StreamingResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates

from core import ScoringType
from core.data_models import ScoringType as ST

from server import db, sse
from server.scoring_service import (
    advancement_plan,
    calculate_event, load_results, roster, dances_of, judges_of, is_complete,
    advancement_proposal, confirm_advancement, scoring_type_of, scoring_kind,
    checked_roster,
)

ADMIN_PASSWORD = os.environ.get("DSPORT_ADMIN_PASSWORD", "admin123")
SCREEN_CONTROL = {"mode": "auto", "comp_id": None}   # 大屏强制模式（v1 内存态，重启归 auto）
PORT = int(os.environ.get("DSPORT_PORT", "8321"))
BASE = os.path.dirname(os.path.abspath(__file__))

app = FastAPI(title="体育舞蹈赛事评分系统 · 服务版", docs_url=None, redoc_url=None)


def _visit_slug(path: str):
    """R53 访问统计桶：把 HTML 页面路径归到工具级 slug；非页面/资源返回 None 不计数。"""
    if path == "/":
        return "portal"
    if path == "/login" or path == "/events" or path.startswith("/events/"):
        return "scoring"
    if path == "/judge" or path.startswith("/judge/"):
        return "scoring"
    if path in ("/staff", "/users"):
        return "scoring"
    if path == "/public" or path.startswith("/public/"):
        return "public"
    if path == "/screen":
        return "screen"
    if path == "/manual":
        return "manual"
    if path == "/competitions":
        return "competitions"
    if path == "/apps":
        return "apps"
    if path.startswith("/apps/"):
        rest = path[len("/apps/"):].strip("/")
        if rest and "/" not in rest:
            return "app:" + rest
    return None


def _parse_rate(s: str, default):
    """'N/窗口秒' → (N, 秒)；解析失败用默认。"""
    try:
        n, w = s.split("/")
        return (max(1, int(n)), max(1, int(w)))
    except Exception:
        return default


RATE_GENERAL = _parse_rate(os.environ.get("DSPORT_RATE_GENERAL", ""), (300, 10))   # 常规页面/接口
RATE_LOGIN = _parse_rate(os.environ.get("DSPORT_RATE_LOGIN", ""), (30, 60))
RATE_AI = _parse_rate(os.environ.get("DSPORT_RATE_AI", ""), (60, 60))   # R171d：浏览器 Agent 一轮对话含 N 次 stream，30/min 会误伤工具循环   # R170 AI 助手会话（按管理员）        # 登录限速（R98d 10→30：比赛日场馆同 IP 下 11 裁判+工作人员集中登录的合法场景；防爆破仍由 api_login 内失败封禁兜底）
MAX_BODY = int(os.environ.get("DSPORT_MAX_BODY", str(220 * 1024 * 1024)))          # 上传保护
_RATE: dict = {}   # (slot, window_start) -> count（内存态，单 worker；重启即清零）


def _compadmin(request: Request):
    """R54 赛事管理员：会话角色为 admin 且绑定 users.role='compadmin' 的账号。
    返回账号行（含 comp_id）；非赛事管理员返回 None。总管理员（环境口令）不建账号、永不受限。"""
    s = _session(request)
    if not s or not s.get("user_id"):
        return None
    u = db.rowdict(db.get_db().execute(
        "SELECT * FROM users WHERE id=? AND role='compadmin' AND active=1", (s["user_id"],)).fetchone())
    return u or None


_COMPCID_RE = re.compile(r"^/(api/)?events/(\d+)")

_NAV_GROUPS = [
    ("prep", "筹备工作台", [
        ("/overview", "① 赛事信息"),
        ("/registrations/setup", "② 设项"),
        ("/registrations", "③ 报名"),
        ("/registrations/review", "④ 报名审核"),
        ("/roster", "⑤ 参赛名单"),
        ("/schedule", "⑥ 赛程编排"),
        ("/staff-links", "⑦ 工作人员与裁判"),
        ("/cert-design", "⑧ 荣誉证书设计"),
    ]),
    ("run", "比赛控制", [
        ("/runboard", "赛程执行总表"),
        ("/advancement", "晋级确认"),
        ("/results", "成绩发布与导出"),
    ]),
    ("show", "展示与公开", [
        ("/screen-control", "大屏控制"),
        ("/team-standings", "团体总分"),
    ]),
]


def _nav_for(path: str, comp_id: int, query: str = ""):
    """R100 两级导航：一级=工作阶段（筹备/比赛/展示），二级=阶段内功能页。
    路径精确/前缀匹配定当前组；场次控制台(/console)归比赛控制组。
    R100b：项目管理与赛程编排同路径不同 tab 参数（?tab=projects），按 query 区分高亮。"""
    base = "/events/{0}".format(comp_id)
    cur_g, cur_l = "", ""
    best_kind = 9   # R173d 0=精确匹配 1=前缀匹配：精确优先（/registrations 与其 /setup、/review 子页互为前缀）
    for gid, glabel, items in _NAV_GROUPS:
        for sub_path, sub_label in items:
            full = base + sub_path
            full_path = full.split("?")[0]
            if path == full_path:
                kind = 0
            elif path.startswith(full_path + "/") or path.startswith(full_path + "#"):
                kind = 1
            else:
                continue
            if "?" in sub_path:
                params = sub_path.split("?", 1)[1]
                if not all(pv.strip() in query for pv in params.split("&")):
                    continue   # 带参数项：query 未命中则不匹配
            else:
                # 无参项让位：同路径存在带参数兄弟项且 query 命中其参数
                sib = [sp0.split("?", 1)[1] for sp0, _sl in items
                       if sp0.split("?", 1)[0] == sub_path and "?" in sp0]
                if sib and any(all(pv.strip() in query for pv in sp.split("&")) for sp in sib):
                    continue
            if kind <= best_kind:
                best_kind = kind
                cur_g, cur_l = gid, sub_label
        if path.startswith(base + "/console/"):
            cur_g, cur_l = "run", "赛程执行总表"
    items_out = [{"path": base + sp, "label": sl} for _, _, its in _NAV_GROUPS for sp, sl in its]
    cur_items = [{"path": base + sp, "label": sl} for gid, _, its in _NAV_GROUPS if gid == cur_g for sp, sl in its]
    # R142 筹备步骤指示：按流程顺序给出 当前步/上一步/下一步
    prep_step = None
    if cur_g == "prep":
        prep_items = [it for gid, _, its in _NAV_GROUPS if gid == "prep" for it in its]
        idx = next((i for i, it in enumerate(prep_items) if it[1] == cur_l), -1)
        prep_step = {"idx": idx + 1, "total": len(prep_items), "label": cur_l,
                     "prev": {"path": base + prep_items[idx - 1][0], "label": prep_items[idx - 1][1]} if idx > 0 else None,
                     "next": {"path": base + prep_items[idx + 1][0], "label": prep_items[idx + 1][1]} if 0 <= idx < len(prep_items) - 1 else None}
    return {"base": base, "groups": _NAV_GROUPS, "cur_group": cur_g, "cur_label": cur_l,
            "items": items_out, "cur_items": cur_items, "prep_step": prep_step}

_COMPCID_DENY_PREFIXES = ("/api/users", "/api/import/json", "/api/import/db",
                          "/api/export/json", "/api/export/db", "/api/backup")


@app.middleware("http")
async def compadmin_scope(request: Request, call_next):
    """R54 赛事管理员作用域中间件：全局能力拒绝；带 competition_id 的路径仅放行自己的赛事；
    /events 列表页与 /users、/files 页重定向到自己的赛程编排页。
    R85：/api/competition-events/{ceid} 路径不含赛事 ID（中间件正则覆盖不到）——在此统一解析
    场次归属并对所有登录会话钳制（compadmin 按绑定赛事、host/marshal/judge 按会话绑定赛事或当前激活赛）。"""
    p_ce = request.url.path
    m_ce = re.match(r"^/api/(?:judge/)?competition-events/(\d+)", p_ce)
    if m_ce:
        s = _session(request)
        if s:
            row = db.get_db().execute("SELECT competition_id FROM events WHERE id=?",
                                      (int(m_ce.group(1)),)).fetchone()
            if row:
                ev_cid = row[0]
                ca_ce = _compadmin(request)
                if ca_ce:
                    if ca_ce["comp_id"] != ev_cid:
                        return JSONResponse({"detail": "赛事管理员仅可操作自己的赛事"}, status_code=403)
                elif s["role"] in ("host", "marshal", "judge", "printer"):
                    eff = s.get("comp_id") or (_active_competition() or {}).get("id")
                    if eff != ev_cid:
                        return JSONResponse({"detail": "该场次不属于您所登录的赛事"}, status_code=403)
    ca = _compadmin(request)
    # R101：nav 注入提前到 compadmin 钳制之前——总管理员（ca=None）同样需要两级导航
    if not request.url.path.startswith("/api/"):
        m2 = _COMPCID_RE.match(request.url.path)
        if m2:
            request.state.nav = _nav_for(request.url.path, int(m2.group(2)), str(request.url.query))
    # R171h 总管理员「页面即上下文」：仅由**/events 页面导航**驱动——
    # /events/<cid>/… 页面把会话赛事同步为该 cid，回到 /events 列表页则清除。
    # 其余请求（API、静态资源等）一律不动会话：页面加载会级联请求 /static/*，
    # 任何宽泛条件都会把刚建立的上下文擦掉。
    p_sync = request.url.path
    s_ctx = _session(request)
    if (s_ctx and s_ctx["role"] == "admin" and request.method == "GET"
            and (p_sync == "/events" or _COMPCID_RE.match(p_sync))):
        m_ctx = _COMPCID_RE.match(p_sync)
        target_cid = int(m_ctx.group(2)) if m_ctx else None
        if target_cid and not db.get_db().execute(
                "SELECT 1 FROM competitions WHERE id=?", (target_cid,)).fetchone():
            target_cid = None   # 已删除的赛事不作为上下文
        if (s_ctx.get("comp_id") or None) != target_cid:
            conn_ctx = db.get_db()
            conn_ctx.execute("UPDATE sessions SET comp_id=? WHERE token=?", (target_cid, s_ctx["token"]))
            conn_ctx.commit()
    if not ca:
        return await call_next(request)
    request.state.is_compadmin = True   # 模板按此隐藏全局能力入口（如数据库备份）
    cid = ca["comp_id"]
    p = request.url.path
    method = request.method

    def deny(msg="赛事管理员无此权限"):
        if p.startswith("/api"):
            return JSONResponse({"detail": msg}, status_code=403)
        return _friendly_error_page(msg + "。<br>请关闭旧页面，从公开赛事重新进入当前赛事。")

    if p.rstrip("/") in ("/events", "/users", "/files"):
        return RedirectResponse(f"/events/{cid}/overview", status_code=302)
    if p == "/api/users" and method in ("GET", "POST"):
        pass  # R56 筹备向导：赛事管理员可创建/查看工作人员（host/marshal），handler 内钳制角色
    elif p.startswith(_COMPCID_DENY_PREFIXES):
        return deny("赛事管理员不可执行全局操作")
    if p == "/api/events" and method == "POST":
        return deny("赛事管理员不可创建赛事")
    if p == "/api/screen-control" and method == "POST":
        return deny("赛事管理员不可修改全局大屏设置")
    m = _COMPCID_RE.match(p)
    if m and int(m.group(2)) != cid:
        # R108：赛事管理员访问其他赛事/已删除赛事的页面 → 静默弹回自己赛事对应页面，
        # 不再显示 404/权限页（观感即「被退出登录」）。API 仍返回 JSON 403/404。
        if not p.startswith("/api/"):
            remainder = p[len("/events/{0}".format(int(m.group(2)))):] or "/overview"
            if remainder.startswith("/console/"):
                remainder = "/runboard"   # 旧场次 id 不属于本赛事 → 落总表
            target = "/events/{0}{1}".format(cid, remainder)
            return RedirectResponse(target, status_code=302)
        gone = not db.get_db().execute("SELECT 1 FROM competitions WHERE id=?",
                                       (int(m.group(2)),)).fetchone()
        if gone:
            return deny("该赛事不存在或已被删除")
        return deny("赛事管理员仅可操作自己的赛事")
    return await call_next(request)


@app.middleware("http")
async def guard(request: Request, call_next):
    """R53 基础防护：请求体大小上限 + 按 IP 固定窗口限速（常规 / 登录两档）+ 429。
    无 client 信息（测试直连/内部调用）不参与限速。"""
    cl = request.headers.get("content-length")
    if cl and cl.isdigit() and int(cl) > MAX_BODY:
        return JSONResponse({"detail": "请求体过大"}, status_code=413)
    cli = request.client
    # 环回豁免：本机健康检查/测试不走限速（DDoS 只可能来自外部，TCP 源无法伪装环回）
    if cli is None or not cli.host or cli.host in ("127.0.0.1", "::1", "testclient"):
        return await call_next(request)
    is_login = request.method == "POST" and request.url.path == "/api/login"
    n, w = RATE_LOGIN if is_login else RATE_GENERAL
    now = int(time.time())
    key = (("L" if is_login else "G") + cli.host, now // w)
    cnt = _RATE.get(key, 0) + 1
    _RATE[key] = cnt
    if len(_RATE) > 20000:          # 防膨胀：直接重置（窗口粒度，影响可忽略）
        _RATE.clear()
        _RATE[key] = cnt
    if cnt > n:
        retry = w - (now % w)
        if request.url.path.startswith("/api"):
            return JSONResponse({"detail": "请求过于频繁，请稍后再试"}, status_code=429,
                                headers={"Retry-After": str(retry)})
        return PlainTextResponse("请求过于频繁，请稍后再试", status_code=429,
                                 headers={"Retry-After": str(retry)})
    return await call_next(request)


@app.middleware("http")
async def security_headers(request: Request, call_next):
    """R53 基础安全响应头（HTTPS 就绪后再补 HSTS）。
    R54b：HTML 页面一律 no-cache——登录页等模板更新后浏览器不得使用旧缓存。"""
    resp = await call_next(request)
    if resp.headers.get("content-type", "").startswith("text/html"):
        resp.headers["Cache-Control"] = "no-cache"
    resp.headers.setdefault("X-Content-Type-Options", "nosniff")
    resp.headers["X-Frame-Options"] = "SAMEORIGIN"
    resp.headers["Referrer-Policy"] = "strict-origin-when-cross-origin"
    return resp


@app.middleware("http")
async def visit_count(request: Request, call_next):
    """R53 访问统计：GET 且 200 且 text/html 的页面按工具桶计一次（接口/静态/下载不计）。"""
    resp = await call_next(request)
    try:
        if request.method == "GET" and resp.status_code == 200                 and resp.headers.get("content-type", "").startswith("text/html"):
            slug = _visit_slug(request.url.path)
            if slug:
                conn = db.get_db()
                conn.execute(
                    "INSERT INTO visit_stats(slug, day, n) VALUES(?, ?, 1) "
                    "ON CONFLICT(slug, day) DO UPDATE SET n = n + 1",
                    (slug, time.strftime("%Y-%m-%d")))
                conn.commit()
    except Exception as e:
        import logging
        logging.getLogger("uvicorn.error").warning("cert bg rasterize failed: %s", e)
    return resp


@app.middleware("http")
async def static_cache_control(request: Request, call_next):
    """静态资源长缓存（R41 压测：300 并发观众突发首访资源级联 P95 14.7s，
    根因是 softReload 周期对 /static 的重复条件请求挤占单 worker 事件循环）。
    静态引用均带 ?v= 版本参数，改版即换 URL，长缓存安全。"""
    resp = await call_next(request)
    if request.url.path.startswith("/static/"):
        # R171e：AI 助手的壳文件（frame/sidebar）内容会随构建演进且自身无版本参数，
        # 一旦被长缓存就会引用旧 bundle——改为 no-cache（每次 revalidate，etag 304 便宜）。
        # 版本化产物（?v=）仍走长缓存。
        if request.url.path in ("/static/ai-frame.html", "/static/ai-sidebar.js"):
            resp.headers["Cache-Control"] = "no-cache"
        else:
            resp.headers["Cache-Control"] = "public, max-age=86400"
    elif request.method == "GET" and not request.url.path.startswith("/api/"):
        # R171n：页面 HTML 一律 no-cache——浏览器对无 Cache-Control 的 HTML 会启发式缓存，
        # 模板改版后用户（尤其手机）可能一直拿到旧页面（本次报名页舞伴改版即踩中）。
        ct = resp.headers.get("content-type", "")
        if ct.startswith("text/html"):
            resp.headers["Cache-Control"] = "no-cache"
    return resp


from fastapi.middleware.gzip import GZipMiddleware
app.add_middleware(GZipMiddleware, minimum_size=1024)   # R70：公开 JSON/HTML 压缩（观众流量大头）
app.mount("/static", StaticFiles(directory=os.path.join(BASE, "static")), name="static")
templates = Jinja2Templates(directory=os.path.join(BASE, "templates"))


# ------------------------------------------------------------------ auth
def _session(request: Request):
    token = request.cookies.get("session")
    if not token:
        return None
    s = db.rowdict(db.get_db().execute("SELECT * FROM sessions WHERE token=?", (token,)).fetchone())
    if not s:
        return None
    # 员工角色（host/marshal）只接受账号制会话：迁移前的无 user_id 会话一律失效
    if s["role"] in ("host", "marshal") and not s.get("user_id"):
        return None
    if s.get("user_id"):
        # 账号制会话：联查账号，停用即失效
        u = db.rowdict(db.get_db().execute(
            "SELECT username, display_name, active FROM users WHERE id=?", (s["user_id"],)).fetchone())
        if not u or not u["active"]:
            return None
        s["username"] = u["username"]
        s["display_name"] = u["display_name"] or u["username"]
    return s


def require_admin(request: Request):
    s = _session(request)
    if not s or s["role"] != "admin":
        raise HTTPException(status_code=401, detail="需要管理员登录")
    return s




def _friendly_error_page(message):
    """R98 页面路由的 404 友好页（旧书签/已删除赛事）：替代裸 JSON。"""
    return HTMLResponse(
        "<!doctype html><html lang=\"zh-CN\"><head><meta charset=\"utf-8\">"
        "<meta name=\"viewport\" content=\"width=device-width, initial-scale=1\">"
        "<title>页面不可用 · 体育舞蹈工具箱</title></head>"
        "<body style=\"font-family:system-ui,sans-serif;max-width:560px;margin:12vh auto;padding:0 20px;text-align:center\">"
        "<h1 style=\"font-size:22px\">页面不可用</h1>"
        "<p style=\"color:#666;line-height:1.6\">" + message + "</p>"
        "<p><a href=\"/competitions\" style=\"display:inline-block;padding:10px 22px;border-radius:8px;"
        "background:#c0392b;color:#fff;text-decoration:none\">从公开赛事进入</a>　"
        "<a href=\"/\" style=\"display:inline-block;padding:10px 22px;border-radius:8px;"
        "background:#eee;color:#333;text-decoration:none\">返回首页</a></p>"
        "</body></html>", status_code=404)


@app.exception_handler(HTTPException)
async def html_auth_redirect(request: Request, exc: HTTPException):
    """页面路由的登录/权限异常改为跳转登录页；404 改为友好提示页（API 路由维持 JSON）。"""
    if not request.url.path.startswith("/api/") and exc.status_code in (401, 403):
        return RedirectResponse("/login", status_code=302)
    if not request.url.path.startswith("/api/") and exc.status_code == 404:
        return _friendly_error_page(str(exc.detail) + "。<br>该赛事可能已结束、被删除，或链接指向旧页面。")
    return JSONResponse({"detail": exc.detail}, status_code=exc.status_code)


def require_judge(request: Request):
    s = _session(request)
    if not s or s["role"] != "judge":
        raise HTTPException(status_code=401, detail="需要裁判登录")
    return s


def require_staff(request: Request, competition_id: int = None):
    """主持人 / 检录长·检录员 共用权限（检录与播报台）。
    R57：绑定本赛事的赛事管理员亦可担任检录/播报（小型赛事一人多角）。"""
    s = _session(request)
    if s and s["role"] == "admin":
        ca = _compadmin(request)
        if ca and (competition_id is None or ca["comp_id"] == competition_id):
            return s
        if not ca:
            return s   # R85：总管理员可代行检录/播报（一人多角的最小实现；compadmin 仍限本赛）
    if not s or s["role"] not in ("host", "marshal", "printer", "player"):
        raise HTTPException(status_code=401, detail="需要主持人、检录员、打印员或播放员登录")
    return s


def login_failures_window(ip: str):
    now = time.time()
    wins = _login_windows.setdefault(ip, [])
    while wins and now - wins[0] > 60:
        wins.pop(0)
    return wins


def login_blocked(ip: str) -> bool:
    return len(login_failures_window(ip)) >= 5


_login_windows = {}
_failed = {}


@app.post("/api/login")
async def api_login(request: Request):
    try:
        body = await request.json()
    except Exception:
        raise HTTPException(status_code=400, detail="请求体须为 JSON")
    role = body.get("role")
    ip = request.client.host if request.client else "?"
    if login_blocked(ip):
        raise HTTPException(status_code=429, detail="失败次数过多，请稍后再试")
    token = secrets.token_urlsafe(32)
    conn = db.get_db()
    bind_cid = body.get("competition_id")
    if bind_cid is not None:
        try:
            bind_cid = int(bind_cid)
        except (TypeError, ValueError):
            raise HTTPException(status_code=400, detail="competition_id 须为整数")

    if role == "admin":
        demo_username = str(body.get("username") or "").strip()
        password = str(body.get("password") or "")
        if demo_username:
            # R54 赛事管理员：账号制登录；会话角色记 admin（页面通行），
            # 能力由 compadmin_scope 中间件按 users.comp_id 钳制。总管理员走环境口令、不建账号。
            urow = db.rowdict(conn.execute(
                "SELECT * FROM users WHERE username=? AND role='compadmin'", (demo_username,)).fetchone())
            if not urow or not _verify_pw(password, urow["pw_hash"]):
                _hash_pw(password)
                login_failures_window(ip).append(time.time())
                raise HTTPException(status_code=403, detail="用户名或口令错误")
            if not urow["active"]:
                login_failures_window(ip).append(time.time())
                raise HTTPException(status_code=403, detail="用户名或口令错误")
            if bind_cid is not None and urow["comp_id"] != bind_cid:
                raise HTTPException(status_code=403, detail="该赛事管理员不属于此赛事")
            conn.execute("INSERT INTO sessions(token, role, user_id, comp_id) VALUES(?, 'admin', ?, ?)",
                         (token, urow["id"], urow["comp_id"]))
        else:
            if body.get("password") != ADMIN_PASSWORD:
                login_failures_window(ip).append(time.time())
                raise HTTPException(status_code=403, detail="口令错误")
            conn.execute("INSERT INTO sessions(token, role, comp_id) VALUES(?, 'admin', ?)", (token, bind_cid))
    elif role in ("host", "marshal", "printer", "player"):
        # 分角色账号制：用户名 + 口令，账号由管理员在「用户管理」页创建/停用
        username = str(body.get("username") or "").strip() or role   # 留空 = 默认账号（host/marshal）
        password = str(body.get("password") or "")
        urow = db.rowdict(conn.execute(
            "SELECT * FROM users WHERE username=? AND role=?", (username, role)).fetchone())
        if not urow or not _verify_pw(password, urow["pw_hash"]):
            _hash_pw(password)   # 时序抹平：不存在的用户名也执行一次等价哈希
            login_failures_window(ip).append(time.time())
            raise HTTPException(status_code=403, detail="用户名或口令错误")
        if not urow["active"]:
            login_failures_window(ip).append(time.time())
            raise HTTPException(status_code=403, detail="用户名或口令错误")
        conn.execute("INSERT INTO sessions(token, role, user_id, comp_id) VALUES(?,?,?,?)",
                     (token, role, urow["id"], bind_cid))
    elif role == "compadmin":   # R76 兼容别名：等价 role=admin+username（E2E/脚本直调），会话角色记 admin
        username = str(body.get("username") or "").strip()
        if not username and bind_cid is not None:
            u0 = db.rowdict(conn.execute(
                "SELECT username FROM users WHERE role='compadmin' AND active=1 AND comp_id=?",
                (bind_cid,)).fetchone())
            username = u0["username"] if u0 else ""
        password = str(body.get("password") or "")
        urow = db.rowdict(conn.execute(
            "SELECT * FROM users WHERE username=? AND role='compadmin'", (username,)).fetchone()) if username else None
        if not urow or not urow["active"] or not _verify_pw(password, urow["pw_hash"]):
            _hash_pw(password)   # 时序抹平：不存在的用户名也执行一次等价哈希
            login_failures_window(ip).append(time.time())
            raise HTTPException(status_code=403, detail="用户名或口令错误")
        if bind_cid is not None and urow["comp_id"] != bind_cid:
            raise HTTPException(status_code=403, detail="该赛事管理员不属于此赛事")
        conn.execute("INSERT INTO sessions(token, role, user_id, comp_id) VALUES(?, 'admin', ?, ?)",
                     (token, urow["id"], urow["comp_id"]))
        role = "admin"   # 响应口径与会话一致
    elif role == "judge":
        code = str(body.get("judge_id") or "")
        row = conn.execute("SELECT * FROM judges WHERE code=? ", (code,)).fetchone()
        # 需限定赛事：任一赛事存在该裁判即可（单激活赛事语义）
        if not row:
            login_failures_window(ip).append(time.time())
            raise HTTPException(status_code=403, detail="裁判 ID 不存在")
        if bind_cid is not None:
            # R55 赛事专属登录：裁判必须属于所登录的赛事
            member = conn.execute("SELECT 1 FROM judges WHERE competition_id=? AND code=?",
                                  (bind_cid, code)).fetchone()
            if not member:
                raise HTTPException(status_code=403, detail="该裁判不属于此赛事")
        conn.execute("INSERT INTO sessions(token, role, judge_code, comp_id) VALUES(?, 'judge', ?, ?)",
                     (token, code, bind_cid))
    else:
        raise HTTPException(status_code=400, detail="未知角色")
    conn.commit()
    resp = JSONResponse({"ok": True, "role": role})
    resp.set_cookie("session", token, httponly=True, samesite="lax")
    return resp


@app.post("/api/logout")
async def api_logout(request: Request):
    token = request.cookies.get("session")
    if token:
        db.get_db().execute("DELETE FROM sessions WHERE token=?", (token,))
        db.get_db().commit()
    resp = JSONResponse({"ok": True})
    resp.delete_cookie("session")
    return resp


# ---- R76 免密直达链接：HMAC 签名（角色+账号+赛事），点开即建会话跳角色首页 ----
def _link_secret(conn):
    row = db.rowdict(conn.execute("SELECT value FROM app_meta WHERE key='link_secret'").fetchone())
    if row:
        return row["value"]
    val = secrets.token_hex(32)
    conn.execute("INSERT OR REPLACE INTO app_meta(key, value) VALUES('link_secret', ?)", (val,))
    conn.commit()
    return val


def _sign_direct(conn, role: str, username: str, competition_id) -> str:
    import hmac as _h
    key = _link_secret(conn).encode()
    msg = f"{competition_id}|{role}|{username}".encode()
    return _h.new(key, msg, "sha256").hexdigest()[:32]


def _check_direct(conn, competition_id, role, username, token) -> bool:
    import hmac as _h
    key = _link_secret(conn).encode()
    msg = f"{competition_id}|{role}|{username}".encode()
    return _h.compare_digest(_h.new(key, msg, "sha256").hexdigest()[:32], token or "")


def _active_competition():
    """兜底：最新激活赛事（仅管理端兜底用；公开页请走 _viewer_competition）。R135 调试赛排除。"""
    return db.rowdict(db.get_db().execute(
        "SELECT * FROM competitions WHERE active=1 AND NOT COALESCE(is_trial, 0) AND NOT COALESCE(is_debug, 0) ORDER BY id DESC").fetchone())


def _viewer_competition(request: Request):
    """R71e 公开页赛事解析（用户拍板：无默认入口概念，观众自选赛事）——
    ?comp=ID 显式指定优先；无参数且仅一个激活赛事时用之；多个激活且未指定 → None（路由重定向列表）。
    演示赛/压测赛 active=0 对观众隐藏，不出现在候选。"""
    try:
        qid = int(request.query_params.get("comp", "") or 0)
    except (TypeError, ValueError):
        qid = 0
    if qid:
        c = db.rowdict(db.get_db().execute(
            "SELECT * FROM competitions WHERE id=? AND active=1", (qid,)).fetchone())
        if c and c.get("is_debug"):
            # R135 调试专用赛：仅总管理员（环境口令会话）可经显式 ?comp= 访问
            s = _session(request)
            if not (s and s.get("role") == "admin" and not s.get("user_id")):
                return None
        return c
    actives = db.rows(db.get_db().execute(
        "SELECT * FROM competitions WHERE active=1 AND NOT COALESCE(is_trial, 0) AND NOT COALESCE(is_debug, 0) ORDER BY id DESC"))
    if len(actives) == 1:
        return actives[0]
    return None


def _current_competition(request: Request):
    """R49 多赛事模型：管理员按会话切换赛事；未选择时回落全局激活赛事。"""
    s = _session(request)
    if s and s.get("comp_id"):
        c = db.rowdict(db.get_db().execute(
            "SELECT * FROM competitions WHERE id=?", (s["comp_id"],)).fetchone())
        if c:
            return c
    return _active_competition()


def _natural_key(s):
    """自然排序键（裁判 J1 < J2 < … < J10；项目 P2 < P10）。字典序会得到 J1、J10、J11、J12、J2…"""
    return [int(t) if t.isdigit() else t for t in re.split(r"(\d+)", str(s))]


def _project_names(conn, competition_id: int):
    """R135 项目编号→项目名称映射（公示口径不展示编号）。"""
    return {r["code"]: (r["name"] or r["code"]) for r in db.rows(conn.execute(
        "SELECT code, name FROM projects WHERE competition_id=?", (competition_id,)))}


def _proj_labels(conn, competition_id: int):
    """R149 场次项目码(P01Z01)→显示名：projects 精确码 → 主干前缀(P01) → 原码。
    公众侧（成绩/总分/大屏/晋级下拉）统一口径，不露内部分组编号。"""
    pn = _project_names(conn, competition_id)
    out = {}
    for r in db.rows(conn.execute(
            "SELECT DISTINCT project_code FROM events WHERE competition_id=?", (competition_id,))):
        c = r["project_code"] or ""
        if c in pn:
            out[c] = pn[c]
        else:
            m0 = re.match(r"^[A-Z]+\d+", c)
            out[c] = pn.get(m0.group(0), c) if m0 else c
    return out


def _public_comp_or_404(competition_id, request=None):
    """R135 公开侧赛事获取：调试专用赛（is_debug）仅总管理员可访问，其余一律 404
    （公开页面 / 公开 API 统一走本入口，防止调试赛真实选手数据外泄）。
    R143 例外：试用赛（is_trial）经显式 ?comp= 链接可访问——报名/查询入口是显式链接打开
    （非枚举面），且试用赛本身面向练习公开。"""
    c = _comp_or_404(competition_id)
    if c.get("is_debug") and not c.get("is_trial"):
        s = _session(request)
        if not (s and s.get("role") == "admin" and not s.get("user_id")):
            raise HTTPException(status_code=404, detail="赛事不存在")
    return c


def _comp_or_404(competition_id):
    c = db.rowdict(db.get_db().execute("SELECT * FROM competitions WHERE id=?", (competition_id,)).fetchone())
    if not c:
        raise HTTPException(status_code=404, detail="赛事不存在")
    return c


def _event_or_404(ceid):
    ev = db.rowdict(db.get_db().execute("SELECT * FROM events WHERE id=?", (ceid,)).fetchone())
    if not ev:
        raise HTTPException(status_code=404, detail="场次不存在")
    return ev


# ------------------------------------------------------------------ pages
@app.get("/", response_class=HTMLResponse)
async def home(request: Request):
    """R55b 工具箱门户：/ 恒为工具箱首页（备案名「体育舞蹈工具箱」落地面）。
    R56c：登录用户不再被重定向——左上角品牌点击必须能回到首页；
    门户页首为已登录角色提供「我的工作台」链接防迷路。"""
    conn = db.get_db()
    stats = {r["slug"]: r["n"] for r in db.rows(
        conn.execute("SELECT slug, SUM(n) AS n FROM visit_stats GROUP BY slug"))}
    player_dl = conn.execute(
        "SELECT COALESCE(SUM(f.downloads), 0) AS d FROM file_objects f "
        "JOIN file_tiers t ON t.id = f.tier_id WHERE t.name = 'party-player'").fetchone()["d"]
    s = _session(request)
    role_home = {("judge"): ("/judge", "我的评分台"),
                 ("marshal"): ("/staff", "检录台"),
                 ("host"): ("/staff", "主持台"),
                 ("admin"): ("/events", "赛事管理")}.get(s["role"]) if s else None
    return templates.TemplateResponse(request, "portal.html", {
        "request": request, "stats": stats, "player_dl": player_dl,
        "role_home": role_home})


@app.get("/login", response_class=HTMLResponse)
async def login_page(request: Request):
    """R55：/login 不再服务评分系统——只保留总管理员登录页；
    裁判旧书签（/login?role=judge&judge=J1）302 到其所属赛事的专属登录页；
    其余情况跳公开赛事列表。"""
    q = request.query_params
    if q.get("role") == "judge":
        code = (q.get("judge") or "").strip()
        if code:
            conn = db.get_db()
            rows = db.rows(conn.execute(
                "SELECT j.competition_id, c.active FROM judges j "
                "JOIN competitions c ON c.id=j.competition_id "
                "WHERE j.code=? AND c.active=1 ORDER BY j.competition_id DESC", (code,)))
            if rows:
                return RedirectResponse(
                    f"/competitions/{rows[0]['competition_id']}/login?role=judge&judge={urllib.parse.quote(code)}",
                    status_code=302)
        return RedirectResponse("/competitions", status_code=302)
    if q.get("role"):
        return RedirectResponse("/competitions", status_code=302)
    return templates.TemplateResponse(request, "login.html", {"request": request})


# ---- R55 公开赛事中心 ----
@app.put("/api/competitions/{competition_id}")
async def api_competition_update(competition_id: int, request: Request = None):
    """R58 赛事信息编辑：名称/日期/地点。总管理员或绑定本赛事的赛事管理员。"""
    require_admin(request)
    ca = _compadmin(request)
    if ca and ca["comp_id"] != competition_id:
        raise HTTPException(status_code=403, detail="赛事管理员仅可编辑自己的赛事")
    comp = _comp_or_404(competition_id)
    body = await request.json()
    name = str(body.get("name") or "").strip()
    if not name:
        raise HTTPException(status_code=400, detail="赛事名称必填")
    if len(name) > 120:
        raise HTTPException(status_code=400, detail="赛事名称过长")
    date = str(body.get("date") or "").strip()[:10]
    location = str(body.get("location") or "").strip()[:120]
    award_top_n = body.get("award_top_n")
    conn = db.get_db()
    if award_top_n is None:
        conn.execute("UPDATE competitions SET name=?, date=?, location=? WHERE id=?",
                     (name, date, location, competition_id))
    else:
        try:
            award_top_n = int(award_top_n)
        except (TypeError, ValueError):
            award_top_n = 0
        conn.execute("UPDATE competitions SET name=?, date=?, location=?, award_top_n=? WHERE id=?",
                     (name, date, location, award_top_n or None, competition_id))
    conn.commit()
    return {"ok": True}


@app.get("/competitions", response_class=HTMLResponse)
async def competitions_page(request: Request):
    """公开赛事列表：卡片展示全部激活中的赛事。"""
    conn = db.get_db()
    s = _session(request)
    super_admin = bool(s and s.get("role") == "admin" and not s.get("user_id"))   # R135 总管理员（环境口令登录，无账号）
    dbg = "" if super_admin else " AND NOT COALESCE(is_debug, 0)"
    comps = db.rows(conn.execute(
        "SELECT id, name, date, location FROM competitions WHERE active=1 AND NOT COALESCE(is_trial, 0)" + dbg + " ORDER BY id DESC"))
    cards = []
    for c in comps:
        evs = db.rows(conn.execute(
            "SELECT status, published FROM events WHERE competition_id=?", (c["id"],)))
        cards.append({**c, "n_events": len(evs),
                      "n_published": sum(1 for e in evs if e["published"]),
                      "n_scoring": sum(1 for e in evs if e["status"] == "scoring")})
    return templates.TemplateResponse(request, "competitions.html", {
        "request": request, "cards": cards})


@app.get("/competitions/{competition_id}", response_class=HTMLResponse)
async def competition_home(request: Request, competition_id: int):
    """赛事专属首页：公开详情（赛程/成绩公告/团体总分）+ 各角色登录入口。
    仅展示激活中的赛事。"""
    conn = db.get_db()
    comp = db.rowdict(conn.execute(
        "SELECT * FROM competitions WHERE id=? AND active=1", (competition_id,)).fetchone())
    if not comp:
        raise HTTPException(status_code=404, detail="赛事尚未开放（未激活或不存在）")
    payload = _public_payload(comp) or {"events": [], "published_results": [],
                                        "team_standings": {"standings": []}}
    # R111c 赛程行点击展开：已发布场次内嵌成绩与晋级下一轮名单
    events = []
    for ev in payload["events"]:
        ev = dict(ev)
        if ev.get("published"):
            nb = _display_names(conn, comp["id"], ev["project_code"])
            res = load_results(ev["id"])
            if res:
                ev["results"] = [{"rank": r["rank"], "number": str(r["competitor_number"]),
                                  "name": nb.get(str(r["competitor_number"]), ""),
                                  "total": r.get("total_score")} for r in res["overall_results"]]
            # R133 多分场：晋级名单 = 下一轮全部分场的并集（fetchone 单场只显示第一个分场）
            nxt_rows = db.rows(conn.execute(
                "SELECT id FROM events WHERE competition_id=? AND project_code=? AND round=?",
                (comp["id"], ev["project_code"], ev["round"] + 1)))
            if nxt_rows:
                nxt_ids = [r["id"] for r in nxt_rows]
                ph = ",".join("?" * len(nxt_ids))
                ev["advanced"] = [{"number": r["competitor_number"], "name": nb.get(str(r["competitor_number"]), "")}
                                  for r in db.rows(conn.execute(
                                      "SELECT DISTINCT competitor_number FROM event_competitors WHERE event_id IN ({0}) "
                                      "ORDER BY CAST(competitor_number AS INTEGER)".format(ph), nxt_ids))]
        events.append(ev)
    payload["events"] = events
    ca = _compadmin(request)
    qr_url = "/api/public/events/{0}/qr?size=6".format(competition_id)
    return templates.TemplateResponse(request, "competition_home.html", {
        "qr_url": qr_url,
        "request": request, "comp": comp, "events": payload["events"],
        "published": payload["published_results"],
        "standings": payload["team_standings"].get("standings", []),
        "is_comp_admin": bool(ca and ca["comp_id"] == competition_id)})


@app.get("/events/{competition_id}/setup", response_class=HTMLResponse)
async def setup_wizard_page(request: Request, competition_id: int):
    """R157 旧筹备向导（R56）下线：与「筹备工作台」两级导航并存造成两套入口，
    统一 302 到赛事总览；「标记筹备完成」入口在总览页。"""
    require_admin(request)
    return RedirectResponse(f"/events/{competition_id}/overview", status_code=302)


@app.post("/events/{competition_id}/setup/complete")
async def setup_complete(competition_id: int, request: Request = None):
    require_admin(request)
    comp = _comp_or_404(competition_id)
    ca = _compadmin(request)
    if ca and ca["comp_id"] != competition_id:
        raise HTTPException(status_code=403, detail="赛事管理员仅可操作自己的赛事")
    db.get_db().execute("UPDATE competitions SET setup_done=1 WHERE id=?", (competition_id,))
    db.get_db().commit()
    return {"ok": True}


@app.get("/competitions/{competition_id}/direct/{role}/{username}/{token}")
async def direct_login(competition_id: int, role: str, username: str, token: str):
    """R76 免密直达：签名链接点开即登录并跳角色首页。链接等同口令，请勿外传。"""
    conn = db.get_db()
    comp = db.rowdict(conn.execute(
        "SELECT * FROM competitions WHERE id=? AND active=1", (competition_id,)).fetchone())
    if not comp:
        raise HTTPException(status_code=404, detail="赛事尚未开放（未激活或不存在）")
    if not _check_direct(conn, competition_id, role, username, token):
        raise HTTPException(status_code=403, detail="直达链接无效（赛事或账号可能已变更）")
    token_new = secrets.token_urlsafe(32)
    ip = None
    if role == "admin":   # 赛事管理员（compadmin 账号，会话角色 admin + comp_id 钳制）
        u = db.rowdict(conn.execute(
            "SELECT id FROM users WHERE username=? AND role='compadmin' AND active=1 AND comp_id=?",
            (username, competition_id)).fetchone())
        if not u:
            raise HTTPException(status_code=403, detail="账号不存在或已停用")
        conn.execute("INSERT INTO sessions(token, role, user_id, comp_id) VALUES(?, 'admin', ?, ?)",
                     (token_new, u["id"], competition_id))
        conn.commit()
        target = "/events/" + str(competition_id) + "/overview"   # R81b：直达统一落总览（未完成向导由总览提示卡引导）
        resp = RedirectResponse(target, status_code=302)
    elif role in ("host", "marshal", "printer", "player"):
        u = db.rowdict(conn.execute(
            "SELECT id FROM users WHERE username=? AND role=? AND active=1", (username, role)).fetchone())
        if not u:
            raise HTTPException(status_code=403, detail="账号不存在或已停用")
        # R81b：直达链接按所点赛事绑定会话（comp_id）——否则 staff 页回落「最新激活赛」会串赛
        conn.execute("INSERT INTO sessions(token, role, user_id, comp_id) VALUES(?, ?, ?, ?)",
                     (token_new, role, u["id"], competition_id))
        conn.commit()
        # R174v printer 直达公示打印台；R174z player 直达音乐播放台
        resp = RedirectResponse("/player" if role == "player" else "/print" if role == "printer" else "/staff",
                                status_code=302)
    elif role == "compadmin":   # 赛事管理员账号（users.role=compadmin，会话角色记 admin）
        u = db.rowdict(conn.execute(
            "SELECT id FROM users WHERE username=? AND role='compadmin' AND active=1 AND comp_id=?",
            (username, competition_id)).fetchone())
        if not u:
            raise HTTPException(status_code=403, detail="账号不存在或已停用")
        conn.execute("INSERT INTO sessions(token, role, user_id, comp_id) VALUES(?, 'admin', ?, ?)",
                     (token_new, u["id"], competition_id))
        resp = RedirectResponse("/events/" + str(competition_id) + "/schedule", status_code=302)
    elif role == "judge":
        j = conn.execute("SELECT 1 FROM judges WHERE competition_id=? AND code=?",
                         (competition_id, username)).fetchone()
        if not j:
            raise HTTPException(status_code=403, detail="裁判不存在")
        conn.execute("INSERT INTO sessions(token, role, judge_code, comp_id) VALUES(?, 'judge', ?, ?)",
                     (token_new, username, competition_id))
        conn.commit()
        resp = RedirectResponse("/judge", status_code=302)
    else:
        raise HTTPException(status_code=400, detail="未知角色")
    resp.set_cookie("session", token_new, httponly=True, samesite="lax")
    return resp


def _direct_link(conn, competition_id: int, role: str, username: str) -> str:
    token = _sign_direct(conn, role, username, competition_id)
    return "/competitions/{0}/direct/{1}/{2}/{3}".format(
        competition_id, role, urllib.parse.quote(username, safe=""), token)


def _abs_url(request, path: str) -> str:
    """R76c：直达链接输出为可复制直开的完整 URL（Caddy 反代 + proxy_headers，base_url 还原真实域名）。"""
    base = str(request.base_url).rstrip("/") if request else ""
    return base + path if base else path


@app.get("/competitions/{competition_id}/login", response_class=HTMLResponse)
async def competition_login_page(request: Request, competition_id: int):
    """赛事专属登录页：登录成功即把会话绑定到本赛事（sessions.comp_id）。"""
    conn = db.get_db()
    comp = db.rowdict(conn.execute(
        "SELECT id, name FROM competitions WHERE id=? AND active=1", (competition_id,)).fetchone())
    if not comp:
        raise HTTPException(status_code=404, detail="赛事尚未开放（未激活或不存在）")
    q = request.query_params
    return templates.TemplateResponse(request, "competition_login.html", {
        "request": request, "comp": comp,
        "role": q.get("role") or "", "judge": q.get("judge") or ""})


@app.get("/events", response_class=HTMLResponse)
async def events_page(request: Request):
    require_admin(request)
    comps = db.rows(db.get_db().execute("SELECT * FROM competitions ORDER BY id DESC"))
    return templates.TemplateResponse(request, "events.html", {"request": request, "comps": comps})


@app.get("/events/{competition_id}/overview", response_class=HTMLResponse)
async def overview_page(request: Request, competition_id: int):
    """R79 赛事总览（管理员登录首页）：阶段 + 筹备清单 + 数据速览 + 下一步动作 + 数据与材料。
    链路梳理：总览是各阶段操作的集散地——筹备去导入/赛程，比赛中进控制台/发布，收官看结果。"""
    require_admin(request)
    comp = _comp_or_404(competition_id)
    conn = db.get_db()
    evs = db.rows(conn.execute(
        "SELECT * FROM events WHERE competition_id=? ORDER BY (run_seq IS NULL), run_seq, code",
        (competition_id,)))
    n_comp = conn.execute("SELECT COUNT(*) c FROM competitors WHERE competition_id=?",
                          (competition_id,)).fetchone()["c"]
    # R173d 报名侧计数（此前「报项条目」错用正式名单表——报名阶段恒 0，与报名页对不上）
    n_reg = conn.execute("SELECT COUNT(*) c FROM registrations WHERE competition_id=? AND status!='rejected'",
                         (competition_id,)).fetchone()["c"]
    n_reg_pend = conn.execute("SELECT COUNT(*) c FROM registrations WHERE competition_id=? AND status='pending'",
                              (competition_id,)).fetchone()["c"]
    n_judge = conn.execute("SELECT COUNT(*) c FROM judges WHERE competition_id=?",
                           (competition_id,)).fetchone()["c"]
    n_unit = conn.execute("SELECT COUNT(DISTINCT unit) c FROM competitors WHERE competition_id=? AND unit!=''",
                          (competition_id,)).fetchone()["c"]
    by = {"pending": 0, "scoring": 0, "calculated": 0, "published": 0}
    for e in evs:
        by[e["status"]] = by.get(e["status"], 0) + 1
    pend = [e for e in evs if e["status"] == "pending"]
    seq_set = sum(1 for e in pend if e["run_seq"])
    next_ev = next((e for e in evs if e["status"] == "pending"), None)
    running_ev = next((e for e in evs if e["status"] in ("scoring", "calculated")), None)
    adv_pending = 0
    for e in evs:
        # R149：只统计「已发布且晋级者尚未回填下一轮」的场次（含第 2 轮以后的预赛）——
        # 旧逻辑只看「已发布 + 有下一轮」，确认之后待办仍常驻
        if e["status"] == "published" and e["advancement_count"] and not _advancement_backfilled(conn, e):
            adv_pending += 1
    if not evs:
        phase = "筹备中"
    elif all(e["status"] == "published" for e in evs):
        phase = "已收官"
    elif by["pending"] == len(evs):
        phase = "待开赛"
    else:
        phase = "比赛中"
    checklist = [
        {"done": n_comp > 0, "label": "正式名单（编入）", "detail": f"{n_comp} 条", "href": f"/events/{competition_id}/roster"},
        {"done": n_reg > 0 and n_reg_pend == 0, "label": "报名审核",
         "detail": f"{n_reg} 条 · 待审 {n_reg_pend}", "href": f"/events/{competition_id}/registrations/review"},
        {"done": n_judge > 0, "label": "裁判名单", "detail": f"{n_judge} 名", "href": f"/events/{competition_id}/roster#judges"},
        {"done": len(evs) > 0, "label": "赛程编排", "detail": f"{len(evs)} 场", "href": f"/events/{competition_id}/schedule"},
        {"done": (not pend) or (seq_set == len(pend) and seq_set > 0), "label": "出场顺序",
         "detail": f"待赛 {len(pend)} 场 · 已排 {seq_set} 场", "href": f"/events/{competition_id}/schedule#run-order-card"},
    ]
    actions = []
    if by["calculated"]:
        actions.append({"urgent": True, "text": f"{by['calculated']} 场已计算、待发布进大屏",
                        "href": f"/events/{competition_id}/results", "btn": "去发布"})
    if running_ev:
        st = "评分中" if running_ev["status"] == "scoring" else "已计算"
        actions.append({"urgent": True, "text": f"「{running_ev['name']}」{st}",
                        "href": f"/events/{competition_id}/console/{running_ev['id']}", "btn": "进控制台"})
    if adv_pending:
        actions.append({"urgent": False, "text": f"{adv_pending} 个预赛已发布，晋级名单待确认",
                        "href": f"/events/{competition_id}/advancement", "btn": "去确认"})
    if next_ev:
        # R149：对外文案用出场序号，不再夹带内部场次编号
        seq_txt = f"第{next_ev['run_seq']}场" if next_ev.get("run_seq") else "下一场"
        actions.append({"urgent": False, "text": f"{seq_txt}：{next_ev['name']}",
                        "href": f"/events/{competition_id}/console/{next_ev['id']}", "btn": "开场"})
    if not actions:
        actions.append({"urgent": False, "text": "暂无待办——全部场次已发布",
                        "href": f"/events/{competition_id}/results", "btn": "看结果"})
    cert_design_events = db.rows(conn.execute(
        "SELECT id, name FROM events WHERE competition_id=? AND status='published' AND scoring_type IN ('顺位法','评分制') "
        "ORDER BY COALESCE(run_seq, 9999) LIMIT 1", (competition_id,)))
    return templates.TemplateResponse(request, "overview.html", {
        "request": request, "comp": comp, "phase": phase, "checklist": checklist, "actions": actions,
        "stats": {"competitors": n_comp, "reg_total": n_reg, "reg_pending": n_reg_pend,
                  "judges": n_judge, "units": n_unit, "events": len(evs),
                  "pending": by["pending"], "scoring": by["scoring"], "calculated": by["calculated"],
                  "published": by["published"]},
        "next_ev": next_ev, "setup_done": bool(comp["setup_done"]),
        "cert_design_events": cert_design_events})


@app.get("/events/{competition_id}/roster", response_class=HTMLResponse)
async def roster_page(request: Request, competition_id: int):
    """R81 名单页：报项名单（按项目分组）+ 裁判名单——总览「查看」的落点，数据随时可看。"""
    require_admin(request)
    comp = _comp_or_404(competition_id)
    conn = db.get_db()
    names = _project_display_names(conn, competition_id)
    entries = db.rows(conn.execute(
        "SELECT number, project_code, name, partner, partner_unit, unit FROM competitors WHERE competition_id=? "
        "ORDER BY project_code, CAST(number AS INTEGER), number", (competition_id,)))
    judges = sorted(db.rows(conn.execute(
        "SELECT code, name, unit FROM judges WHERE competition_id=?", (competition_id,))), key=_natural_key)
    teams = db.rows(conn.execute(
        "SELECT number, name, unit, project_code FROM competitors WHERE competition_id=? AND number LIKE 'T%' ORDER BY number",
        (competition_id,)))
    # R174r 男前女后：双人组合按报名性别交换显示顺序（背号归属不变，与名单 PDF 一致）
    g_map = _gender_by_name(conn, competition_id)

    def _male_first(name, partner, unit, punit, role="", prole=""):
        if name and partner and g_map.get(_reg_norm(name), "") == "女" \
                and g_map.get(_reg_norm(partner), "") == "男":
            return punit, unit, prole, role, partner, name   # 交换后：搭档在前
        return unit, punit, role, prole, name, partner

    for r0 in entries:
        r0["unit"], r0["partner_unit"], r0["role"], r0["partner_role"], r0["name"], r0["partner"] = \
            _male_first(r0.get("name"), r0.get("partner"), r0.get("unit"), r0.get("partner_unit"),
                        r0.get("role"), r0.get("partner_role"))
    unit_stats = db.rows(conn.execute(
        "SELECT unit, COUNT(*) AS pairs FROM competitors WHERE competition_id=? AND number NOT LIKE 'T%' AND unit<>'' GROUP BY unit ORDER BY pairs DESC",
        (competition_id,)))
    # R107 参赛名单（按实际场次编排）：每项目=实际场次去重背番号，详情取报项表（新建档也可）
    event_projects = db.rows(conn.execute(
        "SELECT project_code, MIN(run_seq) seq FROM events WHERE competition_id=? GROUP BY project_code ORDER BY MIN(run_seq)",
        (competition_id,)))
    participants = []
    for p in event_projects:
        code = p["project_code"]
        nums = [r["competitor_number"] for r in db.rows(conn.execute(
            "SELECT DISTINCT ec.competitor_number FROM event_competitors ec JOIN events e ON e.id=ec.event_id "
            "WHERE e.competition_id=? AND e.project_code=? ORDER BY CAST(ec.competitor_number AS INTEGER), ec.competitor_number",
            (competition_id, code)))]
        people = []
        for n in nums:
            c = conn.execute(
                "SELECT name, unit, role, partner, partner_unit, partner_role FROM competitors "
                "WHERE competition_id=? AND number=? ORDER BY project_code LIMIT 1",
                (competition_id, n)).fetchone()
            u0, pu0, ro0, pro0, nm0, pt0 = _male_first(
                (c["name"] if c else "") or "", (c["partner"] if c else "") or "",
                (c["unit"] if c else "") or "", (c["partner_unit"] if c else "") or "",
                (c["role"] if c else "") or "", (c["partner_role"] if c else "") or "")
            people.append({"number": n, "name": nm0, "unit": u0, "role": ro0,
                           "partner": pt0, "partner_unit": pu0, "partner_role": pro0})
        participants.append({"project": code, "name": names.get(code, code),
                             "seq": p["seq"], "people": people, "single": all(
                                 not (x["partner"] or x["partner_unit"]) for x in people)})
    n_awaiting = conn.execute(
        "SELECT COUNT(*) c FROM registrations WHERE competition_id=? AND status='approved'",
        (competition_id,)).fetchone()["c"]
    # R174g 项目 → 场次映射（参赛名单视图的项目卡标注编排状态）
    proj_seq = {p0["project_code"]: p0["seq"] for p0 in db.rows(conn.execute(
        "SELECT project_code, MIN(run_seq) seq FROM events WHERE competition_id=? AND run_seq IS NOT NULL "
        "GROUP BY project_code", (competition_id,)))}
    return templates.TemplateResponse(request, "roster.html", {
        "request": request, "comp": comp, "entries": entries, "judges": judges,
        "project_names": names, "teams": teams, "unit_stats": unit_stats,
        "participants": participants, "n_awaiting_convert": n_awaiting, "proj_seq": proj_seq})


@app.get("/events/{competition_id}/import", response_class=HTMLResponse)
async def import_redirect(competition_id: int):
    """R142：导入功能已按步骤拆分——选手在「③参赛名单」、裁判在「⑤工作人员」、赛程在「④赛程编排」。"""
    return RedirectResponse("/events/{0}/roster".format(competition_id), status_code=302)


@app.get("/events/{competition_id}/schedule", response_class=HTMLResponse)
async def schedule_page(request: Request, competition_id: int):
    require_admin(request)
    comp = _comp_or_404(competition_id)
    conn = db.get_db()
    events = db.rows(conn.execute(
        "SELECT * FROM events WHERE competition_id=? ORDER BY project_code, round, code", (competition_id,)))
    tree = {}
    for ev in events:
        dances = [r["name"] for r in db.rows(conn.execute(
            "SELECT name FROM event_dances WHERE event_id=? ORDER BY ord", (ev["id"],)))]
        n = conn.execute("SELECT COUNT(*) c FROM event_competitors WHERE event_id=?", (ev["id"],)).fetchone()["c"]
        tree.setdefault(ev["project_code"], {"rounds": {}})
        rr = tree[ev["project_code"]]["rounds"].setdefault(ev["round"], [])
        rr.append({"id": ev["id"], "code": ev["code"], "name": ev["name"], "round": ev["round"],
                   "dances": dances, "scoring_type": ev["scoring_type"],
                   "advancement_count": ev["advancement_count"], "status": ev["status"],
                   "published": ev["published"], "run_seq": ev["run_seq"],
                   "break_minutes": ev["break_minutes"],
                   "roster": [str(x) for x in range(n)] or [], "roster_n": n})
    # 序列化友好的结构：{proj: [{round, count, all_done, events:[...]}]}
    tree2 = {}
    for proj, info in tree.items():
        lst = []
        for rnd in sorted(info["rounds"]):
            evs = info["rounds"][rnd]
            for e in evs:
                e["roster"] = []
            all_done = all(e["status"] in ("calculated", "published") for e in evs)
            lst.append({"round": rnd, "count": len(evs), "all_done": all_done, "events": evs})
        tree2[proj] = lst
    import json as _json
    return templates.TemplateResponse(request, "schedule.html", {
        "request": request, "comp": comp, "tree": tree2,
        "tree_json": _json.dumps(tree2, ensure_ascii=False),
        "events": events})


@app.get("/events/{competition_id}/console/{ceid}", response_class=HTMLResponse)
async def console_page(request: Request, competition_id: int, ceid: int):
    require_admin(request)
    comp = _comp_or_404(competition_id)
    ev = _event_or_404(ceid)
    all_competitors = db.rows(db.get_db().execute(
        "SELECT DISTINCT number, name, unit FROM competitors WHERE competition_id=? ORDER BY number", (competition_id,)))
    checked = set(checked_roster(ev["id"]))
    # 同项目下一场（P2 快赢）：优先同项目仍在评分中的最近一场，其次任一未开场场次，供控制台一键跳转
    _conn = db.get_db()
    next_ev = db.rowdict(_conn.execute(
        "SELECT id, code FROM events WHERE competition_id=? AND project_code=? AND id!=? AND status='scoring' "
        "ORDER BY round, id LIMIT 1",
        (competition_id, ev["project_code"], ceid)).fetchone())
    if not next_ev:
        next_ev = db.rowdict(_conn.execute(
            "SELECT id, code FROM events WHERE competition_id=? AND project_code=? AND id!=? AND status='pending' "
            "ORDER BY round, id LIMIT 1",
            (competition_id, ev["project_code"], ceid)).fetchone())
    return templates.TemplateResponse(request, "console.html", {
        "comp": comp, "ev": ev,
        "dances": dances_of(ev["id"]), "roster": roster(ev["id"]),
        "all_competitors": all_competitors, "checked": checked,
        "comp_map": {c["number"]: c for c in all_competitors},
        "checked_n": len(checked), "total": len(roster(ev["id"])),
        "judges": judges_of(competition_id), "result": load_results(ev["id"]),
        "next_ev": next_ev,
    })


@app.get("/events/{competition_id}/results", response_class=HTMLResponse)
async def results_page(request: Request, competition_id: int):
    require_admin(request)
    comp = _comp_or_404(competition_id)
    evs = db.rows(db.get_db().execute(
        "SELECT * FROM events WHERE competition_id=? AND status IN ('calculated','published') ORDER BY project_code, round, code",
        (competition_id,)))
    payload = []
    adv_hints = []
    for ev in evs:
        res = load_results(ev["id"])
        if res:
            payload.append({"ev": ev, "results": res})
        if (ev["status"] == "published" and ev["advancement_count"]
                and not _advancement_backfilled(db.get_db(), ev, res)):   # R149：已回填的不再提示
            adv_hints.append({"code": ev["code"], "name": ev["name"], "run_seq": ev["run_seq"],
                              "round": ev["round"], "project": ev["project_code"], "id": ev["id"]})
    # R67 突出重点：待发布（已计算）场次置顶，已发布按场次序殿后
    payload.sort(key=lambda p: (0 if p["ev"]["status"] == "calculated" else 1, p["ev"]["run_seq"] or 0))
    return templates.TemplateResponse(request, "results.html", {"request": request, "comp": comp,
        "payload": payload, "adv_hints": adv_hints})


@app.get("/staff-guide", response_class=HTMLResponse)
async def staff_guide_page(request: Request):
    """R114 检录/主持快速流程（免登录、打印友好、截图步骤式）。role=marshal|host 控制重点章节。"""
    role = (request.query_params.get("role") or "marshal").lower()
    if role not in ("marshal", "host"):
        role = "marshal"
    return templates.TemplateResponse(request, "staff_guide.html", {"guide_role": role})


@app.get("/judge-guide", response_class=HTMLResponse)
async def judge_guide_page(request: Request):
    """R121 裁判快速流程（截图版，可打印）：与评分页右下角悬浮「?」同一套内容。
    R122c：附带「评分试用赛」二维码（扫码进入与真实评分完全一致的练习场，刷新即重置）。"""
    host = request.headers.get("x-forwarded-host") or request.headers.get("host") or "dancetkt.com"
    scheme = "https" if (request.headers.get("x-forwarded-proto") == "https" or "dancetkt" in host) else "http"
    trial_url = "{0}://{1}/trial/judge".format(scheme, host)
    trial_qr = ""
    try:
        import segno, io, base64
        buf = io.BytesIO()
        segno.make(trial_url, error="m").save(buf, kind="png", scale=6, border=2)
        trial_qr = "data:image/png;base64," + base64.b64encode(buf.getvalue()).decode()
    except ImportError:
        pass
    return templates.TemplateResponse(request, "judge_guide.html", {"trial_qr": trial_qr})


def ensure_trial_competition(conn):
    """R122c 试用评分赛（幂等）：Mark 场 + 顺位决赛场各一，隔离赛事（is_trial=1、公开侧隐藏）。
    单裁判 J1 视角；两场恒为评分中，评分页刷新即重置。"""
    row = db.rowdict(conn.execute("SELECT * FROM competitions WHERE is_trial=1 LIMIT 1").fetchone())
    if row:
        return row
    cur = conn.execute(
        "INSERT INTO competitions(name, date, location, active, is_trial) VALUES('⭐ 评分试用赛（练习专用）', '', '', 1, 1)")
    cid = cur.lastrowid
    conn.execute("INSERT INTO judges(competition_id, code, name) VALUES(?, 'J1', '试用裁判')", (cid,))
    mark_id = conn.execute(
        "INSERT INTO events(competition_id, code, name, project_code, round, scoring_type, advancement_count, status, run_seq) "
        "VALUES(?, 'TRIAL-M', 'Mark 制练习场（预赛）', 'TRIAL', 1, 'Mark制', 4, 'scoring', 1)", (cid,)).lastrowid
    skate_id = conn.execute(
        "INSERT INTO events(competition_id, code, name, project_code, round, scoring_type, advancement_count, status, run_seq) "
        "VALUES(?, 'TRIAL-S', '顺位法练习场（决赛）', 'TRIAL', 1, '顺位法', 0, 'scoring', 2)", (cid,)).lastrowid
    for eid, prefix, count in ((mark_id, "T", 8), (skate_id, "S", 6)):
        for i in range(1, count + 1):
            num = prefix + ("0" + str(i) if i < 10 else str(i))
            conn.execute("INSERT INTO competitors(competition_id, number, project_code, name, unit) VALUES(?,?,?,?,?)",
                         (cid, num, "TRIAL", "演练选手" + num, ""))
            conn.execute("INSERT INTO event_competitors(event_id, competitor_number, checked_in) VALUES(?,?,1)", (eid, num))
        conn.execute("INSERT INTO event_dances(event_id, ord, name) VALUES(?, 1, '华尔兹')", (eid,))
    conn.commit()
    return db.rowdict(conn.execute("SELECT * FROM competitions WHERE id=?", (cid,)).fetchone())


@app.get("/trial/judge", response_class=HTMLResponse)
async def trial_judge(request: Request):
    """R122c 试用评分入口：免口令进入「评分试用赛」J1 裁判视角。
    与真实评分完全一致的页面；试用赛完全隔离，评分页刷新即重置，不影响任何实际赛事。"""
    conn = db.get_db()
    comp = ensure_trial_competition(conn)
    token = secrets.token_hex(16)
    conn.execute("INSERT INTO sessions(token, role, judge_code, comp_id) VALUES(?, 'judge', 'J1', ?)",
                 (token, comp["id"]))
    conn.commit()
    resp = RedirectResponse("/judge", status_code=302)
    resp.set_cookie("session", token, httponly=True, samesite="lax")
    return resp


@app.get("/judge", response_class=HTMLResponse)
async def judge_home(request: Request):
    """R174y 裁判首页 = 等待页：主持人开场后自动跳转当前舞种评分页，不再自由导航。"""
    s = require_judge(request)
    comp = _current_competition(request)
    current_url, current_label = "", ""
    j_disabled = False
    if comp:
        disabled = _disabled_judges(comp["id"])
        j_disabled = s["judge_code"] in disabled
        if not j_disabled:
            scoring = db.rows(db.get_db().execute(
                "SELECT * FROM events WHERE competition_id=? AND status='scoring' AND current_dance!='' "
                "ORDER BY COALESCE(run_seq, 9999), code", (comp["id"],)))
            ev = next((e for e in scoring if e["current_dance"] in dances_of(e["id"])), None)
            if ev:
                current_url = "/judge/competition-events/{0}/dances/{1}".format(
                    ev["id"], urllib.parse.quote(ev["current_dance"]))
                current_label = "{0} · {1}".format(ev["code"], ev["current_dance"])
    schedule_list = []
    if comp:
        for e0 in db.rows(db.get_db().execute(
                "SELECT code, name, status, run_seq, current_dance FROM events WHERE competition_id=? "
                "ORDER BY COALESCE(run_seq, 9999), code", (comp["id"],))):
            schedule_list.append({"code": e0["code"], "name": e0["name"], "status": e0["status"],
                                  "run_seq": e0["run_seq"] or "",
                                  "is_current": e0["status"] == "scoring" and (e0["current_dance"] or "") != ""})
    return templates.TemplateResponse(request, "judge_home.html", {
        "request": request, "comp": comp, "judge_code": s["judge_code"],
        "current_url": current_url, "current_label": current_label, "j_disabled": j_disabled,
        "schedule_list": schedule_list})


def _judge_sheet_status(event_id, judge_code):
    conn = db.get_db()
    dances = dances_of(event_id)
    ev = db.rowdict(conn.execute("SELECT * FROM events WHERE id=?", (event_id,)).fetchone())
    kind = scoring_kind(ev)
    # R130 submitted 与收齐判定同语义：
    # - Mark 制：有任意提交即完成（裁判只勾名额数，未勾选手 0 票是合法状态）
    # - 顺位/评分制：全部已检录选手都有记录（缺一不可，PUT 校验保证）
    checked_n = len(checked_roster(event_id))
    done = []
    for d in dances:
        n = conn.execute(
            "SELECT COUNT(*) c FROM score_records WHERE event_id=? AND dance_name=? AND judge_code=?",
            (event_id, d, judge_code)).fetchone()["c"]
        if kind == "mark":
            submitted = n >= 1
        else:
            submitted = checked_n > 0 and n >= checked_n
        done.append({"dance": d, "submitted": submitted})
    return done


def _quota_eff_final(comp, is_final):
    """R174w 决赛录取名额：决赛场次 advancement_count=0，录取口径取赛事设置的
    证书录取名次（award_top_n，如前 6 名）；非决赛轮或未设置时为 0。"""
    if not is_final:
        return 0
    try:
        return int(comp.get("award_top_n") or 0) if isinstance(comp, dict) else int(comp["award_top_n"] or 0)
    except (TypeError, ValueError):
        return 0


def _quota_eff(ev, checked_n):
    """R174w 自适应晋级名额：检录不足名额时（如报名 8 人到场 6 人），名额按到场数收缩，
    全部检录选手均晋级——评分页/调试代打浮层/确认页同口径，不再显示触不可及的报名名额。"""
    adv_raw = ev["advancement_count"] or 0
    return min(adv_raw, checked_n) if adv_raw and checked_n else adv_raw


@app.get("/judge/competition-events/{ceid}/dances/{dance}", response_class=HTMLResponse)
async def judge_sheet_page(request: Request, ceid: int, dance: str):
    s = require_judge(request)
    ev = _event_or_404(ceid)
    comp = _comp_or_404(ev["competition_id"])
    disabled = _disabled_judges(comp["id"])
    judge_disabled = str(s["judge_code"]) in disabled
    # R112 顶部常驻上/下场导航：全赛事场次序列（run_seq 序），相邻场次评分中才可点
    all_evs = db.rows(db.get_db().execute(
        "SELECT id, code, name, run_seq, status FROM events WHERE competition_id=? "
        "ORDER BY COALESCE(run_seq, 9999), code", (comp["id"],)))
    idx = next((i for i, e in enumerate(all_evs) if e["id"] == ceid), None)
    seq_idx, seq_total = (idx + 1 if idx is not None else 0), len(all_evs)

    def _run_label(e):
        # R135 场次显示口径：场序（第 N 场）为主，编号不出现（comp21 复盘）；
        # 无场序时回退名称（截短），绝不显示系统编号
        if e["run_seq"]:
            return "第{0}场".format(e["run_seq"])
        nm = (e["name"] or "").strip()
        return (nm[:10] + "…") if len(nm) > 11 else (nm or "场次")

    def _nav(e):
        ds = dances_of(e["id"])
        return {"id": e["id"], "code": _run_label(e), "name": e["name"], "status": e["status"],
                "href": "/judge/competition-events/{0}/dances/{1}".format(e["id"], ds[0]) if ds and e["status"] == "scoring" else "",
                "active": bool(ds) and e["status"] == "scoring"}
    # R129 舞种切换导航：本场全部舞种 + 每舞种提交状态（多舞种漏评防线）
    ev_dances = dances_of(ceid)
    my_status = {d["dance"]: d["submitted"] for d in _judge_sheet_status(ceid, s["judge_code"])}
    dance_nav = [{"name": d, "submitted": my_status.get(d, False), "cur": d == dance} for d in ev_dances]
    cur_submitted = next((d["submitted"] for d in dance_nav if d["cur"]), False)
    prev_ev = _nav(all_evs[idx - 1]) if idx and idx > 0 else None
    next_ev = _nav(all_evs[idx + 1]) if idx is not None and idx + 1 < len(all_evs) else None
    # R112f 正在评分场次直达（非本场时导航栏显示）
    scoring_ev = next((e for e in all_evs if e["status"] == "scoring" and e["id"] != ceid), None)
    scoring_nav = _nav(scoring_ev) if scoring_ev else None
    if comp.get("is_trial"):
        # R122c 试用赛：刷新评分页即重置（清空本场全部评分与结果，状态恒为评分中）
        # 必须在回显读取之前执行——裁判拿到的永远是空表
        c0 = db.get_db()
        c0.execute("DELETE FROM score_records WHERE event_id=?", (ceid,))
        c0.execute("DELETE FROM results WHERE event_id=?", (ceid,))
        c0.execute("UPDATE events SET status='scoring', published=0 WHERE id=?", (ceid,))
        c0.commit()
    # R174y 舞种级开场：裁判页跟随主持人推进——待赛回到等待页，非当前舞种重定向当前舞种
    cur_dance = (ev["current_dance"] if "current_dance" in ev.keys() else "") or ""
    if ev["status"] != "scoring":
        # R174y 计算完成/发布后裁判页不再显示——统一回等待页
        return RedirectResponse("/judge", status_code=302)
    if ev["status"] == "scoring" and cur_dance and dance != cur_dance:
        return RedirectResponse(
            "/judge/competition-events/{0}/dances/{1}".format(ceid, urllib.parse.quote(cur_dance)),
            status_code=302)
    roster_list = roster(ev["id"])
    checked = set(checked_roster(ceid))
    rows = {}
    for num in roster_list:
        # R174x 未检录行不回显历史作答：检录撤销后该号的旧分残留在置灰行上，
        # 随草稿/回显反复复活，提交被服务器拒绝且无法自行清除（考核赛实测）
        rows[num] = db.rowdict(db.get_db().execute(
            "SELECT * FROM score_records WHERE event_id=? AND judge_code=? AND dance_name=? AND competitor_number=?",
            (ev["id"], s["judge_code"], dance, num)).fetchone()) if num in checked else None
    # 盲评公平性：评分页不向裁判提供背番号以外的任何选手信息（姓名/单位不出库）
    # 检录门禁：未检录选手置灰且不可评分
    return templates.TemplateResponse(request, "judge_sheet.html", {
        "quota_eff": _quota_eff(ev, len(checked)),
        "ev": ev, "comp": comp, "dance": dance,
        "roster": roster_list, "rows": rows, "checked": checked,
        "is_skating": scoring_kind(ev) == "skating",
        "is_mark": scoring_kind(ev) == "mark",
        "is_score": scoring_kind(ev) == "score",
        "n": len(roster_list),
        "prev_ev": prev_ev, "next_ev": next_ev,
        "seq_idx": seq_idx, "seq_total": seq_total,
        "run_label": _run_label(ev),
        "judge_disabled": judge_disabled, "scoring_nav": scoring_nav,
        "trial": bool(comp.get("is_trial")), "dance_nav": dance_nav,
        "cur_submitted": cur_submitted,
        "debug_judge": None,
    })


# ------------------------------------------------------------------ R135 调试评分（管理员代打，仅试用/调试赛）
def _debug_target_ok(comp, request=None):
    """R135 调试能力口径：试用赛/调试专用赛一律可用；赛事管理员对自己的绑定赛事也可调试
    （调试能力随赛事管理员角色开放，所有调试写操作均有 audit 留痕）。"""
    if comp.get("is_trial") or comp.get("is_debug"):
        return True
    if request is not None:
        ca = _compadmin(request)
        if ca and ca["comp_id"] == comp["id"]:
            return True
        s = _session(request)
        if s and s.get("role") == "admin" and not s.get("user_id"):
            return True   # 总管理员：任意赛事均可调试
    return False


@app.post("/api/events/{competition_id}/debug-generate")
async def api_debug_generate(competition_id: int, request: Request = None):
    """一键生成本场全部启用裁判的全部舞种评分（调试专用）。Mark=前 need 名、顺位=顺序名次、评分=固定分。
    生成后按收齐逻辑自动计算（不自动发布）。"""
    s = require_admin(request)
    comp = _comp_or_404(competition_id)
    if not _debug_target_ok(comp, request):
        raise HTTPException(status_code=403, detail="调试评分仅限试用赛/调试专用赛/赛事管理员本赛操作")
    body = await request.json()
    ceid = int(body.get("ceid") or 0)
    ev = _event_or_404(ceid)
    if ev["competition_id"] != competition_id:
        raise HTTPException(status_code=400, detail="场次不属于该赛事")
    conn = db.get_db()
    # R174v 未开场场次自动开赛：收齐判定只认 scoring 状态——此前在 pending 场次点「生成评分」
    # 会静默不算分，按钮 toast 却提示已计算，发布按钮永不出现（考核赛冒烟实测踩坑）
    auto_opened = False
    if ev["status"] == "pending":
        conn.execute("UPDATE events SET status='scoring' WHERE id=?", (ceid,))
        conn.commit()
        auto_opened = True
        ev = _event_or_404(ceid)
        _audit(_actor_name(s), "event_open", "event:{0}".format(ceid),
               "{0} 调试生成自动开赛".format(ev["code"]), _client_ip(request))
        sse.bus.publish(competition_id, "event_opened", {"event_id": ceid})
    checked = checked_roster(ceid)
    if not checked:
        # 一键调试：未检录则先全部检录
        allnums = roster(ceid)
        conn.execute("UPDATE event_competitors SET checked_in=1, checked_by='debug', checked_at=datetime('now','localtime') "
                     "WHERE event_id=? AND competitor_number IN ({0})".format(",".join("?" * len(allnums))),
                     [ceid] + allnums)
        conn.commit()
        checked = checked_roster(ceid)
    jcodes, _assigned = _event_judges(ev, competition_id)
    disabled = set(_disabled_judges(competition_id))
    jcodes = [j for j in jcodes if j not in disabled]
    if not jcodes:
        raise HTTPException(status_code=400, detail="无启用裁判")
    dances = dances_of(ceid)
    kind = scoring_kind(ev)
    adv = ev["advancement_count"] or 0
    ordered = sorted(checked, key=lambda x: (len(x), x))
    for j in jcodes:
        for dance in dances:
            conn.execute("DELETE FROM score_records WHERE event_id=? AND judge_code=? AND dance_name=?",
                         (ceid, j, dance))
            if kind == "mark":
                for num in ordered[:max(1, min(adv, len(ordered)) or len(ordered))]:
                    conn.execute("INSERT INTO score_records(event_id, judge_code, competitor_number, dance_name, mark, placement) "
                                 "VALUES(?,?,?,?,1,NULL)", (ceid, j, num, dance))
            elif kind == "skating":
                for i, num in enumerate(ordered):
                    conn.execute("INSERT INTO score_records(event_id, judge_code, competitor_number, dance_name, mark, placement) "
                                 "VALUES(?,?,?,?,NULL,?)", (ceid, j, num, dance, i + 1))
            else:
                for i, num in enumerate(ordered):
                    conn.execute("INSERT INTO score_records(event_id, judge_code, competitor_number, dance_name, mark, placement) "
                                 "VALUES(?,?,?,?,?,NULL)", (ceid, j, num, dance, round(9.5 - 0.1 * i, 1)))
    conn.commit()
    _audit(_actor_name(s), "debug_generate", "event:{0}".format(ceid),
           "{0} 生成 {1} 裁判 × {2} 舞种评分".format(ev["code"], len(jcodes), len(dances)), _client_ip(request))
    sse.bus.publish(competition_id, "score_submitted", {"event_id": ceid, "debug": True})
    ev_now = _event_or_404(ceid)
    if dances:
        db.get_db().execute("UPDATE events SET current_dance=? WHERE id=?", (dances[-1], ceid))
        db.get_db().commit()
    auto = _auto_calculate_if_ready(ev_now, comp)
    return {"ok": True, "judges": jcodes, "dances": dances, "checked": len(checked),
            "auto_calculated": auto, "auto_opened": auto_opened,
            "status": ev_now["status"], "note": _auto_calc_notes.get(ceid, "")}


@app.get("/events/{competition_id}/debug-judge/{ceid}/{judge}/{dance}", response_class=HTMLResponse)
async def debug_judge_page(competition_id: int, ceid: int, judge: str, dance: str, request: Request = None):
    """调试浮层：以指定裁判身份渲染与裁判页完全一致的评分 UI（提交走 debug-sheet）。"""
    require_admin(request)
    comp = _comp_or_404(competition_id)
    if not _debug_target_ok(comp, request):
        raise HTTPException(status_code=403, detail="调试评分仅限试用赛/调试专用赛/赛事管理员本赛操作")
    ev = _event_or_404(ceid)
    if ev["competition_id"] != competition_id:
        raise HTTPException(status_code=400, detail="场次不属于该赛事")
    dance = dance
    ev_dances = dances_of(ceid)
    if dance not in ev_dances:
        raise HTTPException(status_code=400, detail="舞种不属于该场次")
    roster_list = roster(ceid)
    checked = set(checked_roster(ceid))
    rows = {}
    for num in roster_list:
        rows[num] = db.rowdict(db.get_db().execute(
            "SELECT * FROM score_records WHERE event_id=? AND judge_code=? AND dance_name=? AND competitor_number=?",
            (ceid, judge, dance, num)).fetchone()) if num in checked else None
    return templates.TemplateResponse(request, "judge_sheet.html", {
        "quota_eff": _quota_eff(ev, len(checked)),   # R174w 调试代打浮层与正式评分页同口径
        "ev": ev, "comp": comp, "dance": dance,
        "roster": roster_list, "rows": rows, "checked": checked,
        "is_skating": scoring_kind(ev) == "skating", "is_mark": scoring_kind(ev) == "mark",
        "is_score": scoring_kind(ev) == "score",
        "n": len(roster_list), "prev_ev": None, "next_ev": None,
        "seq_idx": 0, "seq_total": 0, "run_label": "",
        "judge_disabled": False, "scoring_nav": None,
        "trial": bool(comp.get("is_trial")), "dance_nav": [],
        "debug_judge": judge,
    })


@app.put("/api/events/{competition_id}/debug-sheet")
async def api_debug_sheet(competition_id: int, request: Request = None):
    """调试代打提交：以指定裁判身份写入评分（校验与裁判提交一致），写后按收齐自动计算。"""
    s = require_admin(request)
    comp = _comp_or_404(competition_id)
    if not _debug_target_ok(comp, request):
        raise HTTPException(status_code=403, detail="调试评分仅限试用赛/调试专用赛/赛事管理员本赛操作")
    body = await request.json()
    ceid = int(body.get("ceid") or 0)
    judge = str(body.get("judge") or "").strip()
    dance = str(body.get("dance") or "").strip()
    values = body.get("values") or {}
    if not judge or not dance:
        raise HTTPException(status_code=400, detail="judge/dance 必填")
    ev = _event_or_404(ceid)
    if ev["competition_id"] != competition_id:
        raise HTTPException(status_code=400, detail="场次不属于该赛事")
    # R174v 与调试生成同口径：pending 场次自动开赛（否则代打后静默不算分）
    if ev["status"] == "pending":
        conn = db.get_db()
        conn.execute("UPDATE events SET status='scoring' WHERE id=?", (ceid,))
        conn.commit()
        ev = _event_or_404(ceid)
        _audit(_actor_name(s), "event_open", "event:{0}".format(ceid),
               "{0} 调试代打自动开赛".format(ev["code"]), _client_ip(request))
        sse.bus.publish(competition_id, "event_opened", {"event_id": ceid})
    if dance not in dances_of(ceid):
        raise HTTPException(status_code=400, detail="舞种不属于该场次")
    kind = scoring_kind(ev)
    checked = set(checked_roster(ceid))
    if kind == "mark":
        if not set(map(str, values.keys())) <= checked:
            raise HTTPException(status_code=400, detail="标记对象必须为已检录选手")
        if not any(values.values()):
            raise HTTPException(status_code=400, detail="至少需勾选一名选手")
    else:
        if kind == "score" and set(map(str, values.keys())) != checked:
            raise HTTPException(status_code=400, detail="评分制须为全部已检录选手提交")
        for num, v in values.items():
            if str(num) not in checked:
                raise HTTPException(status_code=400, detail="背号不在已检录名单中: " + str(num))
            if kind == "skating":
                try:
                    p = int(v)
                except (TypeError, ValueError):
                    raise HTTPException(status_code=400, detail="名次必须为整数")
                if not (1 <= p <= max(1, len(checked))):
                    raise HTTPException(status_code=400, detail="名次超出范围")
            else:
                fv = float(v)
                if not (0 <= fv <= 10):
                    raise HTTPException(status_code=400, detail="评分须为 0~10")
    conn = db.get_db()
    conn.execute("DELETE FROM score_records WHERE event_id=? AND judge_code=? AND dance_name=?",
                 (ceid, judge, dance)) if kind == "mark" else None
    for num, v in values.items():
        if kind == "mark":
            if v:
                conn.execute("INSERT INTO score_records(event_id, judge_code, competitor_number, dance_name, mark, placement) "
                             "VALUES(?,?,?,?,1,NULL)", (ceid, judge, str(num), dance))
        else:
            conn.execute(
                "INSERT INTO score_records(event_id, judge_code, competitor_number, dance_name, mark, placement) "
                "VALUES(?,?,?,?,?,?) ON CONFLICT(event_id, dance_name, judge_code, competitor_number) "
                "DO UPDATE SET mark=excluded.mark, placement=excluded.placement, timestamp=datetime('now','localtime')",
                (ceid, judge, str(num), dance, _sheet_mark_value(kind, v), _sheet_placement_value(kind, v)))
    conn.commit()
    _audit(_actor_name(s), "debug_sheet", "event:{0}".format(ceid),
           "{0} 代打 {1}/{2}（{3} 项）".format(ev["code"], judge, dance, len(values)), _client_ip(request))
    sse.bus.publish(competition_id, "score_submitted", {"event_id": ceid, "dance": dance, "judge": judge})
    auto = _auto_calculate_if_ready(_event_or_404(ceid), comp)
    return {"ok": True, "auto_calculated": auto}


# ------------------------------------------------------------------ R139 荣誉证书（模板填充 + 打印）
CERT_DIR_NAME = "cert-templates"
_CN_NUM = {1: "一", 2: "二", 3: "三", 4: "四", 5: "五", 6: "六", 7: "七", 8: "八",
           9: "九", 10: "十"}


def _cn_rank(n):
    if n <= 0:
        return str(n)
    if n <= 10:
        return "第" + _CN_NUM[n] + "名"
    if n < 20:
        return "第十" + _CN_NUM[n - 10] + "名"
    if n < 100:
        t, u = divmod(n, 10)
        return "第" + _CN_NUM.get(t, str(t)) + "十" + (_CN_NUM.get(u, "") if u else "") + "名"
    return "第" + str(n) + "名"



def _escape_xml(t):
    from xml.sax.saxutils import escape as _e
    return _e(str(t))


def _docx_fill(template_bytes, mapping, name_count=None):
    """docx=zip：对 word/document.xml 及页眉页脚做段落级占位符替换。
    段内合并全部 <w:t> 文本后整体替换占位符（容忍占位符被 Word 拆分为多个 run），
    重建为单 run（沿用该段首个 run 的 rPr 格式）。{{选手名单}} 人数多时自动缩小字号。"""
    import io as _io
    import zipfile as _zf
    zin = _zf.ZipFile(_io.BytesIO(template_bytes))
    buf = _io.BytesIO()
    zout = _zf.ZipFile(buf, "w", _zf.ZIP_DEFLATED)
    para_re = re.compile(r"<w:p[ >].*?</w:p>", re.S)
    rpr_re = re.compile(r"<w:rPr>.*?</w:rPr>", re.S)

    def shrink(rpr, cnt):
        m = re.search(r'<w:sz w:val="(\d+)"', rpr)
        base = int(m.group(1)) if m else 28
        new = base - (8 if cnt >= 12 else 6 if cnt >= 8 else 4 if cnt >= 5 else 0)
        new = max(14, new)
        if m:
            rpr = rpr.replace('w:val="%d"' % base, 'w:val="%d"' % new, 1)
        else:
            rpr += '<w:sz w:val="%d"/><w:szCs w:val="%d"/>' % (new, new)
        return rpr

    def repl_para(m0):
        para = m0.group(0)
        texts = re.findall(r"<w:t[^>]*>([^<]*)</w:t>", para)
        combined = "".join(texts)
        if "{{" not in combined:
            return para
        out = combined
        for k, v in mapping.items():
            out = out.replace(k, v)
        i = para.find("<w:r")
        if i < 0:
            return para
        j = para.rfind("</w:r>") + len("</w:r>")
        head, tail = para[:i], para[j:]
        first_run_end = para.find("</w:r>", i) + len("</w:r>")
        first_run = para[i:first_run_end]
        m_rpr = rpr_re.search(first_run)
        rpr = m_rpr.group(0) if m_rpr else ""
        if name_count and name_count >= 5 and "{{选手名单}}" in combined:
            rpr = shrink(rpr, name_count)
        return head + "<w:r>" + rpr + '<w:t xml:space="preserve">' + out + "</w:t></w:r>" + tail

    for item in zin.infolist():
        data = zin.read(item.filename)
        if re.match(r"word/(document|header\d*|footer\d*)\.xml$", item.filename):
            xml = data.decode("utf-8")
            xml = para_re.sub(repl_para, xml)
            data = xml.encode("utf-8")
        zout.writestr(item, data)
    zin.close()
    zout.close()
    return buf.getvalue()


def _docx_split(doc):
    """拆 document.xml → (head 含 <w:body> 前缀, body inner, sectPr 完整段, 尾部)。
    兼容自闭合 <w:sectPr/> 与含子元素的 sectPr。"""
    i = doc.find("<w:body>")
    if i < 0:
        raise ValueError("模板缺少 <w:body>")
    i += len("<w:body>")
    j = doc.find("<w:sectPr", i)
    if j < 0:
        raise ValueError("模板缺少 sectPr")
    k = doc.find("</w:sectPr>", j)
    if k >= 0:
        sect, tail = doc[j:k + len("</w:sectPr>")], doc[k + len("</w:sectPr>"):]
    else:
        k2 = doc.find("/>", j)
        sect, tail = doc[j:k2 + 2], doc[k2 + 2:]
    return doc[:i], doc[i:j], sect, tail




def _cert_members_auto(conn, ev, number):
    """自动名单：主报+搭档（去重保序）。归属规则与 _display_names 同：优先本项目行，
    无则取该背号任意报名行（分组场次 P01Z01 vs 报项 P01A/B/C；单人拆项同理）。
    R159 队列舞：team_members 表有队员名单时整队带出（编入时自动关联，无需手动录入）；
    仍可用 cert_members 手动覆盖。"""
    rows = db.rows(conn.execute(
        "SELECT id, name, unit, partner, partner_unit, project_code FROM competitors "
        "WHERE competition_id=? AND number=?", (ev["competition_id"], str(number))))
    if not rows:
        return [], []
    chosen = [r for r in rows if r["project_code"] == ev["project_code"]] or rows
    r0 = chosen[0]
    # R159 队列舞队员：编入时已逐人关联（competitor_id）——全部参赛舞者自动进证书名单
    members = [r["name"] for r in db.rows(conn.execute(
        "SELECT name FROM team_members WHERE competitor_id=? ORDER BY ord, id", (r0["id"],)))]
    if members:
        names = list(dict.fromkeys([x.strip() for x in (r0["name"], r0["partner"]) if x and x.strip()] + members))
    else:
        names = list(dict.fromkeys([x.strip() for x in (r0["name"], r0["partner"]) if x and x.strip()]))
    units = list(dict.fromkeys([x.strip() for x in (r0["unit"], r0["partner_unit"]) if x and x.strip()]))
    return names, units


def _cert_overrides(conn, ceid):
    return {r["number"]: r["members"] for r in db.rows(conn.execute(
        "SELECT number, members FROM cert_members WHERE event_id=?", (ceid,)))}


@app.get("/events/{competition_id}/cert-design", response_class=HTMLResponse)
async def cert_design_page(request: Request, competition_id: int):
    """R145 筹备阶段：证书设计管理（背景 + 文本框布局，赛事级——一个赛事的证书模板一致）。"""
    require_admin(request)
    comp = _comp_or_404(competition_id)
    return templates.TemplateResponse(request, "cert_designs.html", {
        "request": request, "comp": comp})


@app.get("/events/{competition_id}/certs/{ceid}", response_class=HTMLResponse)
async def certs_page(request: Request, competition_id: int, ceid: int):
    """R145 场次证书页：选设计 + 核对名单 + 生成（设计在筹备阶段「⑥ 荣誉证书设计」维护）。
    R151a：放开到本赛事工作人员——公示打印台的「🏅 证书」按钮是打印员主场，
    此前 require_admin 会把打印员踢到总管理员登录页（E2E 全角色动线抓到）。"""
    require_staff(request, competition_id)
    comp = _comp_or_404(competition_id)
    ev = _event_or_404(ceid)
    conn = db.get_db()
    designs = [dict(r) for r in conn.execute(
        "SELECT id, name, bg_type, fields, created_at FROM cert_designs WHERE competition_id=? ORDER BY id DESC",
        (competition_id,))]
    return templates.TemplateResponse(request, "certs.html", {
        "request": request, "comp": comp, "ev": ev, "designs": designs})


@app.get("/api/events/{competition_id}/certs/designs")
async def api_cert_designs_list(competition_id: int, request: Request = None):
    require_staff(request, competition_id)
    conn = db.get_db()
    rows = [dict(r) for r in db.rows(conn.execute(
        "SELECT id, name, bg_type, fields, created_at FROM cert_designs WHERE competition_id=? ORDER BY id DESC",
        (competition_id,)))]
    return {"designs": rows, "presets": _CERT_PRESETS, "field_types": FIELD_TYPES}


def _cert_design_or_404(competition_id, design_id):
    row = db.rowdict(db.get_db().execute(
        "SELECT * FROM cert_designs WHERE id=? AND competition_id=?", (design_id, competition_id)).fetchone())
    if not row:
        raise HTTPException(status_code=404, detail="证书设计不存在")
    return row


@app.post("/api/events/{competition_id}/certs/designs")
async def api_cert_designs_save(competition_id: int, request: Request = None):
    """创建/更新证书设计：{id?, name, bg_type, bg_b64?, fields:[...]}。背景支持 PDF/图片。"""
    require_admin(request)
    comp = _comp_or_404(competition_id)
    body = await request.json()
    name = str(body.get("name") or "").strip()[:60] or "证书设计"
    bg_type = str(body.get("bg_type") or "none")
    if bg_type not in ("none", "pdf", "image"):
        raise HTTPException(status_code=400, detail="背景类型须为 none/pdf/image")
    fields = body.get("fields") or []
    clean = []
    for f in fields:
        try:
            clean.append({"type": str(f.get("type") or "custom"), "text": str(f.get("text") or "")[:60],
                          "x": float(f.get("x") or 10), "y": float(f.get("y") or 10),
                          "w": max(2, min(100, float(f.get("w") or 30))),
                          "size": max(6, min(60, float(f.get("size") or 16))),
                          "align": f.get("align") if f.get("align") in ("left", "center", "right") else "left",
                          "bold": bool(f.get("bold"))})
        except (TypeError, ValueError):
            raise HTTPException(status_code=400, detail="文本框参数无效")
    conn = db.get_db()
    did = body.get("id")
    bg_fname = None
    if bg_type != "none":
        b64 = str(body.get("bg_b64") or "")
        if b64:
            import base64 as _b64
            data = _b64.b64decode(b64)
            if len(data) > 30 * 1024 * 1024:
                raise HTTPException(status_code=400, detail="背景文件过大（>30MB）")
            if bg_type == "pdf" and not (data[:4] == b"%PDF"):
                raise HTTPException(status_code=400, detail="不是有效的 PDF 文件")
            if bg_type == "image":
                try:
                    from PIL import Image as _PILImage
                    _PILImage.open(io.BytesIO(data)).verify()
                except Exception:
                    raise HTTPException(status_code=400, detail="不是有效的图片文件")
            bg_fname = "bg%d-%s" % (int(time.time()), secrets.token_hex(4)) + (".pdf" if bg_type == "pdf" else ".img")
            if bg_type == "pdf":
                # R146: PDF 背景 → 重制为 150dpi JPEG 单页 PDF（原 PDF 常 10MB+，逐页嵌入生成会爆体积），
                #       同时产出 110dpi PNG 预览（编辑器 WYSIWYG）。重制失败时保留原文件。
                try:
                    import pymupdf as _pm
                    _doc0 = _pm.open(stream=data, filetype="pdf")
                    _pg0 = _doc0[0]
                    _pw0, _ph0 = _pg0.rect.width, _pg0.rect.height
                    _jpg = _pg0.get_pixmap(dpi=150).tobytes("jpg", jpg_quality=85)
                    _doc1 = _pm.open()
                    _p1 = _doc1.new_page(width=_pw0, height=_ph0)
                    _p1.insert_image(_p1.rect, stream=_jpg)
                    data = _doc1.tobytes(deflate=True, garbage=4)
                    _doc1.close()
                    _pix = _pg0.get_pixmap(dpi=110)
                    with open(os.path.join(_cert_design_dir(competition_id), bg_fname + ".preview.png"), "wb") as f:
                        f.write(_pix.tobytes("png"))
                    _doc0.close()
                except Exception as e:
                    import logging
                    logging.getLogger("uvicorn.error").warning("cert bg rasterize failed: %s", e)   # 失败可见（不再静默）
            with open(os.path.join(_cert_design_dir(competition_id), bg_fname), "wb") as f:
                f.write(data)
    if did:
        row = _cert_design_or_404(competition_id, int(did))
        if bg_fname:
            conn.execute("UPDATE cert_designs SET bg_type=?, bg_fname=? WHERE id=?",
                         (bg_type, bg_fname, row["id"]))
        conn.execute("UPDATE cert_designs SET name=?, fields=? WHERE id=?",
                     (name, json.dumps(clean, ensure_ascii=False), row["id"]))
        conn.commit()
        return {"ok": True, "id": row["id"]}
    cur = conn.execute("INSERT INTO cert_designs(competition_id, name, bg_type, bg_fname, fields) VALUES(?,?,?,?,?)",
                       (competition_id, name, bg_type, bg_fname or "",
                        json.dumps(clean, ensure_ascii=False)))
    conn.commit()
    return {"ok": True, "id": cur.lastrowid}


@app.delete("/api/events/{competition_id}/certs/designs/{design_id}")
async def api_cert_designs_delete(competition_id: int, design_id: int, request: Request = None):
    require_admin(request)
    row = _cert_design_or_404(competition_id, design_id)
    conn = db.get_db()
    if row["bg_fname"]:
        try:
            os.remove(os.path.join(_cert_design_dir(competition_id), row["bg_fname"]))
        except OSError:
            pass
    conn.execute("DELETE FROM cert_designs WHERE id=?", (design_id,))
    conn.commit()
    return {"ok": True}


@app.post("/api/events/{competition_id}/certs/designs/{design_id}/regen-preview")
async def api_cert_design_regen_preview(competition_id: int, design_id: int, request: Request = None):
    """R144b：为 PDF 背景按需重新生成预览 PNG（历史设计预览缺失时用）。"""
    require_admin(request)
    row = _cert_design_or_404(competition_id, design_id)
    if row["bg_type"] != "pdf" or not row["bg_fname"]:
        raise HTTPException(status_code=400, detail="该设计不是 PDF 背景")
    path = os.path.join(_cert_design_dir(competition_id), row["bg_fname"])
    try:
        import pymupdf as _pm
        doc0 = _pm.open(path)
        pix = doc0[0].get_pixmap(dpi=110)
        with open(path + ".preview.png", "wb") as f:
            f.write(pix.tobytes("png"))
        doc0.close()
    except Exception as e:
        raise HTTPException(status_code=500, detail="栅格化失败: " + str(e))
    return {"ok": True}


@app.get("/api/events/{competition_id}/certs/designs/{design_id}/bg")
async def api_cert_designs_bg(competition_id: int, design_id: int, request: Request = None):
    """背景文件预览（pdf/image）。"""
    require_admin(request)
    row = _cert_design_or_404(competition_id, design_id)
    if row["bg_type"] == "none" or not row["bg_fname"]:
        raise HTTPException(status_code=404, detail="无背景")
    path = os.path.join(_cert_design_dir(competition_id), row["bg_fname"])
    preview = request.query_params.get("preview") == "1"
    ppath = path + ".preview.png"
    if row["bg_type"] == "pdf" and (preview or not os.path.exists(ppath)):
        # R144b：PDF 预览图缺失时按需栅格化（pymupdf）
        try:
            import pymupdf as _pm
            doc0 = _pm.open(path)
            pix = doc0[0].get_pixmap(dpi=110)
            with open(ppath, "wb") as f:
                f.write(pix.tobytes("png"))
            doc0.close()
        except Exception:
            pass
        if os.path.exists(ppath):
            with open(ppath, "rb") as f:
                return Response(f.read(), media_type="image/png")   # R145b preview=1 → 栅格图
    with open(path, "rb") as f:
        data = f.read()
    mtype = "application/pdf" if row["bg_type"] == "pdf" else "image/png"
    return Response(data, media_type=mtype)


def _reportlab_font():
    """注册中文字体（复用既有候选路径）。"""
    from reportlab.pdfbase import pdfmetrics
    from reportlab.pdfbase.ttfonts import TTFont
    candidates = [
        os.path.expanduser("~/.fonts/wqy-zenhei.ttc"),
        os.path.expanduser("~/fonts/wqy-zenhei.ttc"),
        "/usr/share/fonts/truetype/wqy/wqy-zenhei.ttc",
        "/System/Library/Fonts/PingFang.ttc",            # macOS 本地开发
        "/System/Library/Fonts/STHeiti Light.ttc",       # macOS 本地开发
    ]
    for p in candidates:
        if os.path.exists(p):
            try:
                pdfmetrics.registerFont(TTFont("chinese", p, subfontIndex=0))
                return "chinese"
            except Exception:
                continue
    return "Helvetica"


def _field_value(f, ev, comp, names, unit, rank, day):
    t = f.get("type")
    if t == "name":
        # R174w 姓名栏含全部参赛成员：双人 "A / B"（发放对象在前），单人即本人
        return " / ".join(names) if names else ""
    if t == "names_all":
        return "、".join(names)
    if t == "project":
        return ev["name"]
    if t == "rank_cn":
        return _cn_rank(rank)
    if t == "rank_num":
        return str(rank)
    if t == "date":
        return day
    if t == "comp":
        return comp["name"]
    if t == "unit":
        return unit
    if t == "custom":
        return f.get("text") or ""
    return ""


def _cert_pages_meta(conn, ev, comp, over, ceid):
    """按名次展开 → [(背号, 名次, [本人开头的名单]), ...]。
    R174w 赛事设置 award_top_n：仅录取前 N 名（按名次值截断——第 N 名并列同分同证）。"""
    res = load_results(ceid)
    if not res or not res.get("overall_results"):
        raise HTTPException(status_code=400, detail="该场次暂无已计算成绩")
    ranks = sorted(res["overall_results"], key=lambda r: (float(r["rank"]), str(r["competitor_number"])))
    top_n = comp.get("award_top_n") if isinstance(comp, dict) else comp["award_top_n"]
    if top_n:
        ranks = [r for r in ranks if float(r["rank"]) <= float(top_n)]
    day = (comp["date"] or "").strip() or time.strftime("%Y-%m-%d")
    pages = []
    for r0 in ranks:
        num = str(r0["competitor_number"])
        rank = int(r0["rank"])
        names, units = _cert_members_auto(conn, ev, num)
        if num in over:
            names = [x.strip() for x in over[num].split("\n") if x.strip()]
        if not names:
            names = [num]
        unit = "、".join(units)
        # R174w 一人一张：每页姓名含全部参赛成员，本页发放对象姓名排在最前
        # （双人=两张，各自 "本人 / 搭档"；组队=每人一张全队名单）
        for nm in names:
            pages.append((num, rank, [nm] + [x for x in names if x != nm], unit, day))
    return pages


def _fit_text_size(text, font_name, font_size, max_width):
    """R145d：测量文本宽度，超出 max_width 时逐步缩小字号直到适配或到下限。"""
    from reportlab.pdfbase.pdfmetrics import stringWidth
    w = stringWidth(text, font_name, font_size)
    if w <= max_width:
        return font_size
    while font_size > 6:
        font_size -= 0.5
        if stringWidth(text, font_name, font_size) <= max_width:
            return font_size
    return 6.0


def _wrap_names(names, font_name, font_size, max_width):
    """R145d 多人名单自动换行：按宽度约束拆为多行（每行尽量满，不拆单人名）。"""
    from reportlab.pdfbase.pdfmetrics import stringWidth
    lines, cur = [], ""
    for nm in names:
        sep = "、" if cur else ""
        candidate = cur + sep + nm
        if stringWidth(candidate, font_name, font_size) <= max_width:
            cur = candidate
        else:
            if cur:
                lines.append(cur)
            cur = nm
    if cur:
        lines.append(cur)
    return lines


def _cert_draw_page(cv, fields, ev, comp, num, rank, names, unit, day, pw, ph, font="chinese"):
    for f in fields:
        val = _field_value(f, ev, comp, names, unit, rank, day)
        size = float(f.get("size") or 16)
        x = float(f.get("x") or 0) / 100.0 * pw
        y_top = float(f.get("y") or 0) / 100.0 * ph
        w_px = float(f.get("w") or 30) / 100.0 * pw
        align = f.get("align") or "left"
        cv.setFillColorRGB(0, 0, 0)
        f_type = f.get("type") or ""

        if f_type == "names_all" or (f_type == "name" and len(names) > 1 and f.get("multi")):
            # 多人名单：自动换行 + 缩字号适配 w 区域
            fs = size
            lines = _wrap_names(names, font, fs, w_px)
            while len(lines) > 3 and fs > 8:
                fs -= 1
                lines = _wrap_names(names, font, fs, w_px)
            line_h = fs * 1.4
            for li, line in enumerate(lines):
                ly = y_top - li * line_h
                cv.setFont(font, fs)
                if align == "center":
                    cv.drawCentredString(x + w_px / 2, ly, line)
                elif align == "right":
                    cv.drawRightString(x + w_px, ly, line)
                else:
                    cv.drawString(x, ly, line)
        else:
            # 单行字段：自动缩字号适配 w 区域（R145d 核心改进）
            fs = _fit_text_size(val, font, size, w_px) if w_px > 0 and val else size
            cv.setFont(font, fs)
            if align == "center":
                cv.drawCentredString(x + w_px / 2, y_top, val)
            elif align == "right":
                cv.drawRightString(x + w_px, y_top, val)
            else:
                cv.drawString(x, y_top, val)


@app.get("/api/events/{competition_id}/certs/{ceid}")
async def api_certs_data(competition_id: int, ceid: int, request: Request = None):
    require_staff(request, competition_id)
    comp = _comp_or_404(competition_id)
    ev = _event_or_404(ceid)
    conn = db.get_db()
    res = load_results(ceid)
    over = _cert_overrides(conn, ceid)
    top_n = comp.get("award_top_n") if isinstance(comp, dict) else comp["award_top_n"]
    ranks = []
    if res:
        for r0 in res.get("overall_results", []):
            if top_n and float(r0["rank"]) > float(top_n):
                continue
            num = str(r0["competitor_number"])
            names, units = _cert_members_auto(conn, ev, num)
            if num in over:
                names = [x.strip() for x in over[num].split("\n") if x.strip()]
            ranks.append({"rank": r0["rank"], "number": num,
                          "names": names, "unit": "、".join(units),
                          "override": num in over})
        ranks.sort(key=lambda x: (x["rank"], x["number"]))
    return {"award_top_n": top_n, "ev": {"id": ev["id"], "code": ev["code"], "name": ev["name"],
                   "scoring_type": ev["scoring_type"], "cert_printed_at": ev["cert_printed_at"] if "cert_printed_at" in ev.keys() else ""},
            "ranks": ranks}


@app.post("/api/events/{competition_id}/certs/{ceid}/members")
async def api_certs_members(competition_id: int, ceid: int, request: Request = None):
    """保存某背号的证书名单覆盖（每行一个姓名；集体项目用）。"""
    require_admin(request)
    _event_or_404(ceid)
    body = await request.json()
    number = str(body.get("number") or "").strip()
    members = str(body.get("members") or "").replace("、", "\n").replace(",", "\n")
    names = [x.strip() for x in members.split("\n") if x.strip()]
    conn = db.get_db()
    if names:
        conn.execute("INSERT INTO cert_members(event_id, number, members) VALUES(?,?,?) "
                     "ON CONFLICT(event_id, number) DO UPDATE SET members=excluded.members",
                     (ceid, number, "\n".join(names)))
    else:
        conn.execute("DELETE FROM cert_members WHERE event_id=? AND number=?", (ceid, number))
    conn.commit()
    return {"ok": True, "names": names}


# ------------------------------------------------------------------ R141 公示打印台（打印员角色）
@app.get("/player", response_class=HTMLResponse)
async def player_page(request: Request):
    """R174z 音乐播放台（player 角色主页）：跟随 dance_opened 自动播放，支持手动/颁奖模式。
    载入即恢复现场：若已有评分中场次，直接显示当前舞种与曲目（不依赖实时事件）。"""
    s = require_staff(request)
    comp = _current_competition(request)
    now_ev, now_dance = 0, ""
    if comp:
        ev = db.rowdict(db.get_db().execute(
            "SELECT * FROM events WHERE competition_id=? AND status='scoring' AND current_dance!='' "
            "ORDER BY COALESCE(run_seq, 9999), code LIMIT 1", (comp["id"],)).fetchone())
        if ev and (ev["current_dance"] or "") in dances_of(ev["id"]):
            now_ev, now_dance = ev["id"], ev["current_dance"]
    return templates.TemplateResponse(request, "player.html", {
        "request": request, "comp": comp, "who": s.get("display_name") or s["role"], "role": s["role"],
        "now_ev": now_ev, "now_dance": now_dance})


@app.get("/print", response_class=HTMLResponse)
async def print_desk(request: Request):
    """R141 公示打印台：打印员角色主页——只展示各场次的发布/打印情况与打印入口。"""
    s = require_staff(request, _current_competition(request).get("id") if _current_competition(request) else None)
    comp = _current_competition(request)
    conn = db.get_db()
    items = []
    if comp:
        evs = db.rows(conn.execute(
            "SELECT id, code, name, project_code, round, scoring_type, status, published, announced, run_seq, "
            "advancement_count, cert_printed_at FROM events WHERE competition_id=? "
            "ORDER BY COALESCE(run_seq, 9999), round, project_code, code", (comp["id"],)))
        next_rounds = {(r["project_code"], r["round"]) for r in db.rows(conn.execute(
            "SELECT DISTINCT project_code, round FROM events WHERE competition_id=?", (comp["id"],)))}
        for ev in evs:
            ev = dict(ev)
            ev["is_final"] = (ev["project_code"], ev["round"] + 1) not in next_rounds
            ev["cert_needed"] = ev["status"] == "published" and ev["scoring_type"] in ("顺位法", "评分制")
            items.append(ev)
    return templates.TemplateResponse(request, "print.html", {
        "request": request, "comp": comp, "items": items, "who": s.get("display_name") or s["role"]})


@app.get("/events/{competition_id}/print/view/{ceid}", response_class=HTMLResponse)
async def print_view_page(request: Request, competition_id: int, ceid: int):
    """公示/打印视图：已发布成绩的打印友好页（非决赛=晋级结果表；决赛=名次表），打开即自动打印。"""
    s = require_staff(request, competition_id)
    comp = _comp_or_404(competition_id)
    ev = _event_or_404(ceid)
    conn = db.get_db()
    res = load_results(ceid)
    rows = (res or {}).get("overall_results", [])
    nb = _display_names(conn, competition_id, ev["project_code"])
    next_rounds = {(r["project_code"], r["round"]) for r in db.rows(conn.execute(
        "SELECT DISTINCT project_code, round FROM events WHERE competition_id=?", (competition_id,)))}
    is_final = (ev["project_code"], ev["round"] + 1) not in next_rounds
    items = []
    for r0 in rows:
        num = str(r0["competitor_number"])
        names, units = _cert_members_auto(conn, ev, num)
        items.append({"rank": r0["rank"], "number": num, "names": "、".join(names) or num,
                      "unit": "、".join(units), "total": r0.get("total_score"),
                      "adv": bool(r0.get("advancement_status"))})
    return templates.TemplateResponse(request, "print_view.html", {
        "request": request, "comp": comp, "ev": ev, "items": items, "names": nb,
        "is_final": is_final,
        "adv": ev["advancement_count"] or _quota_eff_final(comp, is_final),
        "now": time.strftime("%Y-%m-%d %H:%M")})


@app.get("/events/{competition_id}/print/view", response_class=HTMLResponse)
async def print_view_batch_page(request: Request, competition_id: int, ids: str = ""):
    """R149 合并打印：所选多场次公示表合并为一页打印视图（打印台勾选后一键打印）。
    与单场 /print/view/{ceid} 同口径；仅已发布场次有效。"""
    s = require_staff(request, competition_id)
    comp = _comp_or_404(competition_id)
    conn = db.get_db()
    want = []
    for x in (ids or "").split(","):
        x = x.strip()
        if x.isdigit():
            want.append(int(x))
    if not want:
        raise HTTPException(status_code=400, detail="未提供场次（ids 参数）")
    next_rounds = {(r["project_code"], r["round"]) for r in db.rows(conn.execute(
        "SELECT DISTINCT project_code, round FROM events WHERE competition_id=?", (competition_id,)))}
    sections = []
    for ceid in want:
        ev = db.rowdict(conn.execute(
            "SELECT * FROM events WHERE id=? AND competition_id=?", (ceid, competition_id)).fetchone())
        if not ev or not ev["published"]:
            continue
        res = load_results(ceid)
        rows = (res or {}).get("overall_results", [])
        nb = _display_names(conn, competition_id, ev["project_code"])
        is_final = (ev["project_code"], ev["round"] + 1) not in next_rounds
        items = []
        for r0 in rows:
            num = str(r0["competitor_number"])
            nm, units = _cert_members_auto(conn, ev, num)
            items.append({"rank": r0["rank"], "number": num, "names": "、".join(nm) or num,
                          "unit": "、".join(units), "total": r0.get("total_score"),
                          "adv": bool(r0.get("advancement_status"))})
        sections.append({"ev": ev, "rows": items, "is_final": is_final,
                         "adv": ev["advancement_count"] or _quota_eff_final(comp, is_final)})
    if not sections:
        raise HTTPException(status_code=400, detail="所选场次均未发布，暂无可打印内容")
    return templates.TemplateResponse(request, "print_view_multi.html", {
        "request": request, "comp": comp, "sections": sections,
        "now": time.strftime("%Y-%m-%d %H:%M")})


# ------------------------------------------------------------------ R141 证书 v2：背景 + 文本框（设计器/生成）
_CERT_PRESETS = [
    {"key": "std4", "name": "标准四行（背景已印选手姓名/组别/名次/比赛日期栏）",
     "fields": [
         {"type": "name", "x": 43.0, "y": 54.5, "size": 16, "align": "left", "bold": False},
         {"type": "project", "x": 43.0, "y": 61.5, "size": 16, "align": "left", "bold": False},
         {"type": "rank_cn", "x": 43.0, "y": 68.5, "size": 16, "align": "left", "bold": False},
         {"type": "date", "x": 47.0, "y": 75.5, "size": 14, "align": "left", "bold": False},
     ]},
    {"key": "big3", "name": "简洁三行（选手姓名/名次/比赛日期）",
     "fields": [
         {"type": "name", "x": 40.0, "y": 52.0, "size": 20, "align": "center", "bold": True},
         {"type": "rank_cn", "x": 40.0, "y": 62.0, "size": 18, "align": "center", "bold": False},
         {"type": "date", "x": 40.0, "y": 72.0, "size": 14, "align": "center", "bold": False},
     ]},
]

FIELD_TYPES = [
    ("name", "选手姓名（每位选手一份，本人姓名）"),
    ("names_all", "全体选手名单（本人姓名开头）"),
    ("project", "项目名称（组别）"),
    ("rank_cn", "名次（中文：第一名）"),
    ("rank_num", "名次（数字）"),
    ("date", "比赛日期"),
    ("comp", "赛事名称"),
    ("unit", "单位"),
    ("custom", "固定文本"),
]


def _cert_design_dir(competition_id):
    base = os.path.dirname(db.DEFAULT_DB)
    d = os.path.join(base, CERT_DIR_NAME, "design-%d" % competition_id)
    os.makedirs(d, exist_ok=True)
    return d


@app.post("/api/events/{competition_id}/certs/{ceid}/generate-v2")
async def api_certs_generate_v2(competition_id: int, ceid: int, request: Request = None):
    """证书 v2 生成：背景（PDF/图片）+ 文本框按坐标填充。输出单一 PDF（每位选手一页，按名次排序）。
    mode=overlay：仅文本套打版——固定 A4 画布、不合并背景，供打印到已印制证书空白上
    （模板背景为 A4 时坐标百分比 1:1 对位；此前只有含背景的整版输出，套打需手动抠文本）。"""
    s = require_staff(request, competition_id)
    comp = _comp_or_404(competition_id)
    ev = _event_or_404(ceid)
    body = await request.json()
    design = _cert_design_or_404(competition_id, int(body.get("design_id") or 0))
    fields = json.loads(design["fields"] or "[]")
    if not fields:
        raise HTTPException(status_code=400, detail="该设计没有文本框——请先在编辑器中添加")
    overlay = (body.get("mode") or "full") == "overlay"
    conn = db.get_db()
    over = _cert_overrides(conn, ceid)
    pages = _cert_pages_meta(conn, ev, comp, over, ceid)

    from reportlab.pdfgen import canvas as rl_canvas
    from pypdf import PdfReader as _PdfReader, PdfWriter as _PdfWriter

    font = _reportlab_font()
    writer = _PdfWriter()
    bg_reader = None
    bg_img = None
    bg_path = None
    pw, ph = 595.0, 842.0   # R150：无背景设计走 A4 缺省页尺寸（此前 bg_type=none 时 NameError 500，CI 动线 G 抓到）
    bg_type = design["bg_type"]
    if not overlay and bg_type != "none" and design["bg_fname"]:
        bg_path = os.path.join(_cert_design_dir(competition_id), design["bg_fname"])
    if not overlay and bg_type == "pdf" and bg_path:
        bg_reader = _PdfReader(bg_path)
        box = bg_reader.pages[0].mediabox
        pw, ph = float(box.width), float(box.height)
    elif not overlay and bg_type == "image" and bg_path:
        from PIL import Image as _PILImage
        im = _PILImage.open(bg_path)
        pw, ph = 595.0, 595.0 * im.size[1] / max(1, im.size[0])
        bg_img = bg_path
    if overlay:
        pw, ph = 595.0, 842.0   # 套打版固定 A4：模板背景同为 A4 时，百分比坐标 1:1 对位
    for (num, rank, names, unit, day) in pages:
        buf = io.BytesIO()
        cv = rl_canvas.Canvas(buf, pagesize=(pw, ph))
        if bg_img:
            cv.drawImage(bg_img, 0, 0, width=pw, height=ph)
        _cert_draw_page(cv, fields, ev, comp, num, rank, names, unit, day, pw, ph, font)
        cv.showPage()
        cv.save()
        page_reader = _PdfReader(io.BytesIO(buf.getvalue()))
        if bg_reader is not None:
            # R145c：pypdf 7.x 需在 writer 内操作——每页建子 writer 承载背景副本，合并 overlay 后转交主 writer
            sub = _PdfWriter()
            sub.add_page(bg_reader.pages[0])
            sub.pages[0].merge_page(page_reader.pages[0])
            writer.add_page(sub.pages[0])
        else:
            writer.add_page(page_reader.pages[0])

    out = io.BytesIO()
    writer.write(out)
    out_bytes = out.getvalue()

    conn.execute("UPDATE events SET cert_printed_at=datetime('now','localtime') WHERE id=?", (ceid,))
    conn.commit()
    _audit(_actor_name(s), "cert_print_v2", "event:{0}".format(ceid),
           "{0} 生成 {1} 份证书（设计 {2}{3}）".format(ev["code"], len(pages), design["name"],
                                                 "，套打版" if overlay else ""), _client_ip(request))
    sse.bus.publish(competition_id, "cert_printed", {"event_id": ceid, "copies": len(pages)})
    stamp = time.strftime("%Y%m%d%H%M")
    return Response(out_bytes, media_type="application/pdf",
                    headers={"Content-Disposition": "attachment; filename=certs-{0}-{1}.pdf".format(ev["code"], stamp)})


# ------------------------------------------------------------------ R174z 音乐播放（player 角色）
def _music_dir(competition_id: int):
    """音乐文件根目录：data/music/{赛事id}/{舞种}/文件——开源仓库零音乐内容（R174z 合规口径）。"""
    return os.path.join(FILES_ROOT, "..", "music", str(competition_id))


def _music_tracks_db(competition_id: int, dance: str = None):
    q = "SELECT * FROM music_tracks WHERE competition_id=?"
    args = [competition_id]
    if dance:
        q += " AND dance=?"
        args.append(dance)
    return db.rows(db.get_db().execute(q + " ORDER BY dance, id", args))


def _music_scan(conn, competition_id: int, actor: str, ip: str):
    """扫描 data/music/{cid}/{舞种}/ 下的音频文件入库（幂等：按 fname 去重保序）。"""
    root = _music_dir(competition_id)
    added = 0
    if not os.path.isdir(root):
        return 0
    for dance in sorted(os.listdir(root)):
        dpath = os.path.join(root, dance)
        if not os.path.isdir(dpath):
            continue
        known = {r["fname"] for r in db.rows(conn.execute(
            "SELECT fname FROM music_tracks WHERE competition_id=? AND dance=?",
            (competition_id, dance)))}
        for fname in sorted(f for f in os.listdir(dpath)
                            if f.lower().endswith((".mp3", ".flac", ".m4a", ".wav")) and not f.startswith(".")):
            if fname in known:
                continue
            size = os.path.getsize(os.path.join(dpath, fname))
            conn.execute("INSERT INTO music_tracks(competition_id, dance, fname, orig_name, size, uploaded_by) "
                         "VALUES(?,?,?,?,?,?)", (competition_id, dance, fname, fname, size, actor))
            added += 1
    return added


@app.get("/api/events/{competition_id}/music/manifest")
async def api_music_manifest(competition_id: int, request: Request = None):
    """R174z 音乐清单：{舞种: [{id, name}]}——player 页与颁奖手动播放共用。"""
    require_staff(request, competition_id)
    conn = db.get_db()
    out = {}
    for r in _music_tracks_db(competition_id):
        out.setdefault(r["dance"], []).append({"id": r["id"], "name": r["orig_name"]})
    return {"tracks": out}


@app.get("/api/events/{competition_id}/music/stream/{track_id}")
async def api_music_stream(competition_id: int, track_id: int, request: Request = None):
    """R174z 音频流（含 Range 分段，支持播放器拖动/续播）。仅工作人员/播放员可拉取。"""
    require_staff(request, competition_id)
    r0 = db.rowdict(db.get_db().execute(
        "SELECT * FROM music_tracks WHERE id=? AND competition_id=?", (track_id, competition_id)).fetchone())
    if not r0:
        raise HTTPException(status_code=404, detail="曲目不存在")
    fpath = os.path.join(_music_dir(competition_id), r0["dance"], r0["fname"])
    if not os.path.isfile(fpath):
        raise HTTPException(status_code=404, detail="音频文件缺失")
    size = os.path.getsize(fpath)
    rng = request.headers.get("range")
    mime = "audio/mpeg" if fpath.lower().endswith(".mp3") else "audio/flac" if fpath.lower().endswith(".flac")         else "audio/mp4" if fpath.lower().endswith(".m4a") else "audio/wav"
    if rng:
        try:
            s0 = int(rng.split("=")[1].split("-")[0])
        except (ValueError, IndexError):
            s0 = 0
        e0 = min(size - 1, s0 + 512 * 1024 - 1)
        with open(fpath, "rb") as f:
            f.seek(s0)
            data = f.read(e0 - s0 + 1)
        return Response(content=data, status_code=206, media_type=mime, headers={
            "Content-Range": "bytes %d-%d/%d" % (s0, e0, size),
            "Accept-Ranges": "bytes"})
    return Response(content=open(fpath, "rb").read(), media_type=mime, headers={"Accept-Ranges": "bytes"})


@app.post("/api/events/{competition_id}/music/control")
async def api_music_control(competition_id: int, request: Request = None):
    """R174z 音乐控制指令（主持/管理 → SSE → player 页跟随执行）。
    action: play / pause / stop / next / prev / track（指定曲目 ID）/ volume。"""
    s = require_staff(request, competition_id)
    comp = _comp_or_404(competition_id)
    body = await request.json()
    action = str(body.get("action") or "").strip()
    if action not in ("play", "pause", "stop", "next", "prev", "track", "volume"):
        raise HTTPException(status_code=400, detail="未知操作")
    payload = {"action": action, "by": _actor_name(s)}
    if action == "track":
        payload["track_id"] = int(body.get("track_id") or 0)
    if action == "volume":
        payload["volume"] = float(body.get("volume") or 0.8)
    sse.bus.publish(competition_id, "music_command", payload)
    return {"ok": True, "action": action}


@app.get("/api/events/{competition_id}/music/current")
async def api_music_current(competition_id: int, request: Request = None):
    """R174y 当前评分舞种查询（player 页 SSE 兜底轮询用）。"""
    require_staff(request, competition_id)
    comp = _comp_or_404(competition_id)
    ev = db.rowdict(db.get_db().execute(
        "SELECT id, current_dance FROM events WHERE competition_id=? AND status='scoring' AND current_dance!='' "
        "ORDER BY COALESCE(run_seq, 9999), code LIMIT 1", (competition_id,)).fetchone())
    if ev and (ev["current_dance"] or "") in dances_of(ev["id"]):
        return {"event_id": ev["id"], "dance": ev["current_dance"]}
    return {"event_id": 0, "dance": ""}


@app.post("/api/events/{competition_id}/music/scan")
async def api_music_scan(competition_id: int, request: Request = None):
    """R174z 重新扫描曲库目录入库（管理员/播放员；幂等）。"""
    s = require_staff(request, competition_id)
    added = _music_scan(db.get_db(), competition_id, _actor_name(s), _client_ip(request))
    return {"ok": True, "added": added}


# ------------------------------------------------------------------ 用户与角色管理（管理员）
@app.get("/users", response_class=HTMLResponse)
async def users_page(request: Request):
    require_admin(request)
    return templates.TemplateResponse(request, "users.html", {"request": request})


@app.get("/api/users")
async def api_users_list(request: Request = None):
    require_admin(request)
    rows = db.rows(db.get_db().execute(
        "SELECT id, username, role, display_name, active, created_at FROM users "
        "WHERE role IN ('host','marshal','printer') ORDER BY role, username"))
    return {"users": rows}


@app.post("/api/users")
async def api_users_create(request: Request = None):
    require_admin(request)
    try:
        body = await request.json()
    except Exception:
        raise HTTPException(status_code=400, detail="请求体须为 JSON")
    username = str(body.get("username") or "").strip()
    password = str(body.get("password") or "")
    role = str(body.get("role") or "").strip()
    display_name = str(body.get("display_name") or "").strip()
    if not username or not password:
        raise HTTPException(status_code=400, detail="用户名与口令必填")
    if len(password) < 6:
        raise HTTPException(status_code=400, detail="口令至少 6 位")
    if len(username) > 64 or len(display_name) > 64:
        raise HTTPException(status_code=400, detail="用户名/显示名最长 64 字符")
    comp_id = body.get("competition_id")
    if role not in ("host", "marshal", "compadmin", "printer", "player"):
        raise HTTPException(status_code=400, detail="角色须为 host / marshal / compadmin")
    if _compadmin(request) and role == "compadmin":
        raise HTTPException(status_code=403, detail="赛事管理员不可创建赛事管理员账号")
    if role == "compadmin":
        # R54 赛事管理员：必须绑定赛事
        try:
            comp_id = int(comp_id)
        except (TypeError, ValueError):
            raise HTTPException(status_code=400, detail="赛事管理员必须绑定 competition_id")
        if not db.rowdict(db.get_db().execute(
                "SELECT id FROM competitions WHERE id=?", (comp_id,)).fetchone()):
            raise HTTPException(status_code=400, detail="绑定的赛事不存在")
    else:
        comp_id = None
    conn = db.get_db()
    dup = db.rowdict(conn.execute(
        "SELECT id, role, active FROM users WHERE username=? COLLATE NOCASE", (username,)).fetchone())
    if dup and dup["role"] == "compadmin" and role == "compadmin":
        # R57：同名赛事管理员 → 改绑/重置（总管理员重建演示赛时的固定动作）
        conn.execute("UPDATE users SET pw_hash=?, pw_plain=?, comp_id=?, active=1, display_name=? WHERE id=?",
                     (_hash_pw(password), password, comp_id, display_name or username, dup["id"]))
        conn.execute("DELETE FROM sessions WHERE user_id=?", (dup["id"],))
        conn.commit()
        return {"ok": True, "username": username, "role": role, "comp_id": comp_id, "rebound": True}
    if dup:
        if not dup["active"]:
            raise HTTPException(status_code=400,
                                detail="用户名已存在（该同名账号当前为停用状态，可在列表中启用或改用其他用户名）")
        raise HTTPException(status_code=400, detail="用户名已存在（不区分大小写）")
    conn.execute(
        "INSERT INTO users(username, pw_hash, pw_plain, role, display_name, comp_id) VALUES(?,?,?,?,?,?)",
        (username, _hash_pw(password), password, role, display_name or username, comp_id))
    conn.commit()
    return {"ok": True, "username": username, "role": role, "comp_id": comp_id}


@app.post("/api/users/{user_id}/password")
async def api_users_password(user_id: int, request: Request = None):
    s = require_admin(request)
    try:
        body = await request.json()
    except Exception:
        raise HTTPException(status_code=400, detail="请求体须为 JSON")
    password = str(body.get("password") or "")
    if len(password) < 6:
        raise HTTPException(status_code=400, detail="口令至少 6 位")
    conn = db.get_db()
    cur = conn.execute("UPDATE users SET pw_hash=?, pw_plain=? WHERE id=? AND role IN ('host','marshal','printer')",
                       (_hash_pw(password), password, user_id))
    conn.execute("DELETE FROM sessions WHERE user_id=?", (user_id,))   # 重置口令即踢下线
    conn.commit()
    if not cur.rowcount:
        raise HTTPException(status_code=404, detail="账号不存在")
    urow = conn.execute("SELECT username, display_name FROM users WHERE id=?", (user_id,)).fetchone()
    _audit(_actor_name(s), "user_password", f"user:{user_id}",
           "重置 {0}（{1}）口令".format((urow["display_name"] or urow["username"]) if urow else "?",
                                       urow["username"] if urow else "?"),
           _client_ip(request))
    return {"ok": True}


@app.post("/api/users/{user_id}/active")
async def api_users_active(user_id: int, request: Request = None):
    s = require_admin(request)
    try:
        body = await request.json()
    except Exception:
        raise HTTPException(status_code=400, detail="请求体须为 JSON")
    state = 1 if body.get("active") else 0
    conn = db.get_db()
    cur = conn.execute("UPDATE users SET active=? WHERE id=? AND role IN ('host','marshal','printer')",
                       (state, user_id))
    if not cur.rowcount:
        raise HTTPException(status_code=404, detail="账号不存在")
    if not state:
        conn.execute("DELETE FROM sessions WHERE user_id=?", (user_id,))   # 停用即踢下线
    conn.commit()
    urow = conn.execute("SELECT username, display_name FROM users WHERE id=?", (user_id,)).fetchone()
    _audit(_actor_name(s), "user_active", f"user:{user_id}",
           "{0} → {1}".format((urow["display_name"] or urow["username"]) if urow else "?",
                              "启用" if state else "停用"),
           _client_ip(request))
    return {"ok": True, "active": bool(state)}


@app.get("/api/stats")
async def api_stats(request: Request = None):
    """R53 访问统计（admin）：各工具桶 累计/今日/近7天。"""
    require_admin(request)
    conn = db.get_db()
    today = time.strftime("%Y-%m-%d")
    d7 = time.strftime("%Y-%m-%d", time.localtime(time.time() - 6 * 86400))
    totals = db.rows(conn.execute(
        "SELECT slug, SUM(n) AS n FROM visit_stats GROUP BY slug ORDER BY n DESC"))
    today_m = {r["slug"]: r["n"] for r in db.rows(
        conn.execute("SELECT slug, n FROM visit_stats WHERE day = ?", (today,)))}
    d7_m = {r["slug"]: r["n"] for r in db.rows(
        conn.execute("SELECT slug, SUM(n) AS n FROM visit_stats WHERE day >= ? GROUP BY slug", (d7,)))}
    return {"items": [{"slug": r["slug"], "total": r["n"],
                       "today": today_m.get(r["slug"], 0),
                       "d7": d7_m.get(r["slug"], 0)} for r in totals]}


_ROBOTS = """User-agent: *
Disallow: /api/
Disallow: /events
Disallow: /judge
Disallow: /staff
Disallow: /users
Disallow: /files/
Allow: /
Allow: /public/
Allow: /manual
Allow: /apps/
"""


@app.get("/robots.txt", include_in_schema=False)
async def robots_txt():
    """私有工作区不索引；门户/公开页/手册/应用可索引。"""
    return PlainTextResponse(_ROBOTS, media_type="text/plain")


@app.get("/api/audit")
async def api_audit(request: Request = None, limit: int = 200):
    """敏感操作审计查询（管理员）：最新 limit 条，倒序。"""
    require_admin(request)
    limit = max(1, min(int(limit), 500))
    rows = db.rows(db.get_db().execute(
        "SELECT id, actor, action, target, detail, ip, created_at FROM audit_log ORDER BY id DESC LIMIT ?",
        (limit,)))
    return {"items": rows}


@app.get("/manual", response_class=HTMLResponse)
async def manual_page(request: Request):
    """操作手册（赛事完整周期各角色动线，实机截图说明）。"""
    return templates.TemplateResponse(request, "manual.html", {"request": request})


def _public_fingerprint(competition_id):
    """公开页变更指纹（R41）：发布门数 + 场次数 + 最大场次 id。
    廉价索引聚合（<1ms），覆盖发布/撤回/建场/删场四类变更。"""
    row = db.get_db().execute(
        "SELECT (SELECT COUNT(*) FROM results r JOIN events e ON e.id=r.event_id "
        " WHERE e.competition_id=?) AS pub, "
        "(SELECT COUNT(*) FROM events WHERE competition_id=?) AS n, "
        "(SELECT COALESCE(MAX(id),0) FROM events WHERE competition_id=?) AS m",
        (competition_id, competition_id, competition_id)).fetchone()
    return f'W/"{row["pub"]}-{row["n"]}-{row["m"]}"'


_PUBLIC_PAGE_CACHE = {}   # (cid, page) -> (fingerprint, html_bytes)；单 worker 内存态


def _etag_page(request: Request, cid: int, page: str, fingerprint: str, render):
    """公开页条件请求 + 渲染缓存（R41 压测优化）：观众页内容只随指纹变化——
    1) If-None-Match 命中指纹 → 304（免渲染免传输）；
    2) 指纹未变但无条件头 → 直发上次渲染的 HTML（免渲染免查询，300 并发同指纹只渲染一次）；
    3) 指纹变化 → 渲染一次并更新缓存。压测背景：单 worker 下每请求全量渲染 Jinja 是
       300 观众突发期 HTML P95 5s 的 CPU 瓶颈。"""
    inm = request.headers.get("if-none-match")
    if inm and inm.strip() == fingerprint:
        return Response(status_code=304, headers={"ETag": fingerprint, "Cache-Control": "no-cache"})
    entry = _PUBLIC_PAGE_CACHE.get((cid, page))
    if entry and entry[0] == fingerprint:
        html = entry[1]
    else:
        resp = render()
        html = resp.body if isinstance(resp.body, bytes) else str(resp.body).encode()
        _PUBLIC_PAGE_CACHE[(cid, page)] = (fingerprint, html)
    return HTMLResponse(html, headers={"ETag": fingerprint, "Cache-Control": "no-cache"})


@app.api_route("/public/schedule", methods=["GET", "HEAD"], response_class=HTMLResponse)
async def public_schedule(request: Request):
    comp = _viewer_competition(request)
    if comp is None:
        return RedirectResponse("/competitions", status_code=302)
    evs = []
    if comp:
        evs = db.rows(db.get_db().execute(
            "SELECT code,name,project_code,round,status,run_seq FROM events WHERE competition_id=? "
            "ORDER BY COALESCE(run_seq, 9999), round, project_code, code",
            (comp["id"],)))
    fp = _public_fingerprint(comp["id"]) if comp else 'W/"0-0-0"'
    return _etag_page(request, comp["id"] if comp else 0, "schedule", fp, lambda: templates.TemplateResponse(
        request, "public_schedule.html", {"request": request, "comp": comp, "events": evs}))


@app.api_route("/public/results", methods=["GET", "HEAD"], response_class=HTMLResponse)
async def public_results(request: Request):
    comp = _viewer_competition(request)
    if comp is None:
        return RedirectResponse("/competitions", status_code=302)
    payload = []
    if comp:
        next_rounds = {(r["project_code"], r["round"]) for r in db.get_db().execute(
            "SELECT DISTINCT project_code, round FROM events WHERE competition_id=?", (comp["id"],))}
        evs = db.rows(db.get_db().execute(
            "SELECT * FROM events WHERE competition_id=? AND published=1 ORDER BY project_code, round, code", (comp["id"],)))
        for ev in evs:
            name_by_number = _display_names(db.get_db(), comp["id"], ev["project_code"])
            res = load_results(ev["id"])
            if res:
                payload.append({"ev": ev, "results": res, "names": name_by_number,
                                "is_final": (ev["project_code"], ev["round"] + 1) not in next_rounds,
                                "is_mark": scoring_kind(ev) == "mark",
                                "adv": ev["advancement_count"] or _quota_eff_final(
                                    comp, (ev["project_code"], ev["round"] + 1) not in next_rounds)})
    standings = _team_standings(comp["id"], published_only=True) if comp else {"standings": []}
    fp = _public_fingerprint(comp["id"]) if comp else 'W/"0-0-0"'
    return _etag_page(request, comp["id"] if comp else 0, "results", fp, lambda: templates.TemplateResponse(
        request, "public_results.html",
        {"request": request, "comp": comp, "payload": payload, "standings": standings,
         "pn": _proj_labels(db.get_db(), comp["id"]) if comp else {}}))


@app.get("/screen", response_class=HTMLResponse)
async def screen_page(request: Request):
    comp = _viewer_competition(request)
    if comp is None:
        return RedirectResponse("/competitions", status_code=302)
    return templates.TemplateResponse(request, "screen.html", {"request": request, "comp": comp})


# ------------------------------------------------------------------ admin API
@app.get("/api/events")
async def api_events(request: Request):
    require_admin(request)
    comps = db.rows(db.get_db().execute(
        "SELECT c.*, (SELECT COUNT(*) FROM events e WHERE e.competition_id=c.id) event_count FROM competitions c ORDER BY c.id DESC"))
    return {"events": comps}


@app.post("/api/events")
async def api_create_event(request: Request):
    require_admin(request)
    body = await request.json()
    name = (body.get("name") or "").strip()
    if not name:
        raise HTTPException(status_code=400, detail="赛事名称必填")
    conn = db.get_db()
    cur = conn.execute("INSERT INTO competitions(name, date, location, active) VALUES(?,?,?,0)",
                       (name, body.get("date") or "", body.get("location") or ""))
    conn.commit()
    return {"ok": True, "id": cur.lastrowid}


@app.post("/api/events/{competition_id}/activate")
async def api_activate(competition_id: int, request: Request = None):
    require_admin(request)
    comp = _comp_or_404(competition_id)
    conn = db.get_db()
    # R49 多赛事模型：多赛事可同时 active，不再互斥
    conn.execute("UPDATE competitions SET active=1 WHERE id=?", (competition_id,))
    conn.commit()
    # 同步操作人的会话赛事选择
    _session(request)  # 确保 session 存在
    return {"ok": True}


@app.post("/api/events/{competition_id}/deactivate")
async def api_deactivate(competition_id: int, request: Request = None):
    """R71d：停用赛事（从公开赛事列表与全局公开入口移除；数据保留，可再激活）。"""
    require_admin(request)
    _comp_or_404(competition_id)
    conn = db.get_db()
    conn.execute("UPDATE competitions SET active=0 WHERE id=?", (competition_id,))
    conn.commit()
    return {"ok": True}


def _delete_competition_cascade(conn, competition_id: int):
    """删除赛事及全部从属数据（AI competition_delete 与管理页删除共用）。
    R171h 补齐 registrations / 绑定 compadmin 账号——此前会残留孤儿行。"""
    for ev in db.rows(conn.execute("SELECT id FROM events WHERE competition_id=?", (competition_id,))):
        conn.execute("DELETE FROM score_records WHERE event_id=?", (ev["id"],))
        conn.execute("DELETE FROM event_dances WHERE event_id=?", (ev["id"],))
        conn.execute("DELETE FROM event_competitors WHERE event_id=?", (ev["id"],))
        conn.execute("DELETE FROM results WHERE event_id=?", (ev["id"],))
    for t in ("events", "competitors", "judges", "projects", "registrations"):
        conn.execute("DELETE FROM {0} WHERE competition_id=?".format(t), (competition_id,))
    conn.execute("DELETE FROM users WHERE comp_id=? AND role='compadmin'", (competition_id,))
    conn.execute("DELETE FROM competitions WHERE id=?", (competition_id,))
    conn.commit()


@app.delete("/api/events/{competition_id}")
async def api_delete_event(competition_id: int, request: Request = None):
    s = require_admin(request)
    comp = db.rowdict(db.get_db().execute(
        "SELECT name FROM competitions WHERE id=?", (competition_id,)).fetchone())
    conn = db.get_db()
    _delete_competition_cascade(conn, competition_id)
    _audit(_actor_name(s), "event_delete", f"event:{competition_id}",
           comp["name"] if comp else "", _client_ip(request))
    return {"ok": True}


def _project_member_numbers(conn, competition_id: int, project_code: str):
    """R133 场次项目的报名背号集合：精确码 → 主干前缀回退（P01Z02→P01A/B/C，同 _display_names 规则）。
    供开赛名单校验与晋级回填互斥校验使用。单人拆项等无本项目报名行的背号由调用方
    以「既有名单」兜底（api_open），不在本函数放宽。"""
    codes = {r["project_code"] for r in db.rows(conn.execute(
        "SELECT DISTINCT project_code FROM competitors WHERE competition_id=?", (competition_id,)))}
    q = "SELECT number FROM competitors WHERE competition_id=? AND project_code=?"
    args = [competition_id, project_code]
    if project_code not in codes:
        m0 = re.match(r"^[A-Z]+\d+", project_code or "")
        if m0 and m0.group(0) != project_code:
            q = "SELECT number FROM competitors WHERE competition_id=? AND project_code LIKE ?"
            args = [competition_id, m0.group(0) + "%"]
    return {r["number"] for r in db.rows(conn.execute(q, args))}


def _gender_by_name(conn, competition_id):
    """R174r 姓名→性别映射（报名表口径）：本人 gender + 搭档 partner_gender。
    男前女后显示专用——姓名归一化后取首见性别（报名行在前，搭档行兜底）。"""
    g = {}
    for r0 in db.rows(conn.execute(
            "SELECT name, gender FROM registrations WHERE competition_id=? AND name!='' AND gender IN ('男','女')",
            (competition_id,))):
        g.setdefault(_reg_norm(r0["name"]), r0["gender"])
    for r0 in db.rows(conn.execute(
            "SELECT partner, partner_gender FROM registrations WHERE competition_id=? "
            "AND partner!='' AND partner_gender IN ('男','女')", (competition_id,))):
        g.setdefault(_reg_norm(r0["partner"]), r0["partner_gender"])
    return g


def _display_names(conn, competition_id: int, project_code=None):
    """背番号→显示名：双人项目「张三 / 李四」（partner 为 R71 组合搭档列，纯展示），
    单人项目即本人。计分/检录/晋级仍按背番号一人一号。
    R71b：搭档按场次语义——同号在不同项目可配不同搭档，传 project_code 过滤该项目的行；
    不传则跨项目聚合（仅限与场次无关的展示）。"""
    q = "SELECT number, name, partner FROM competitors WHERE competition_id=?"
    args = [competition_id]
    if project_code is not None:
        q += " AND project_code=?"
        args.append(project_code)
    out = {}
    # R112c 分组场次码回退：场次 project_code=P01Z01 而报项行=P01A/B/C——精确码查空时
    # 按项目主干（正则 ^[A-Z]+\d+ 提取，如 P01Z01→P01）LIKE 前缀重查
    if project_code is not None and project_code not in {r["project_code"] for r in db.rows(
            conn.execute("SELECT DISTINCT project_code FROM competitors WHERE competition_id=?", (competition_id,)))}:
        m0 = re.match(r"^[A-Z]+\d+", project_code or "")
        if m0 and m0.group(0) != project_code:
            q = "SELECT number, name, partner FROM competitors WHERE competition_id=? AND project_code LIKE ?"
            args = [competition_id, m0.group(0) + "%"]
    # R174r 男前女后所需性别映射：本人 gender + 搭档 partner_gender（报名表口径，与名单 PDF 一致）
    g_by_name = _gender_by_name(conn, competition_id)
    for r in db.rows(conn.execute(q, args)):
        n = (r["name"] or "").strip()
        pt = (r["partner"] or "").strip()
        # R174r 双人组合男生在前：按报名性别交换显示顺序（背号归属与数据不变，纯展示口径）。
        # 此前只有参赛名单 PDF 交换了顺序，出场单/赛程表/评分页等仍按报名先后显示。
        if n and pt and g_by_name.get(_reg_norm(n), "") == "女" and g_by_name.get(_reg_norm(pt), "") == "男":
            disp = pt + " / " + n
        else:
            disp = (n + (" / " + pt if pt else "")) if n else pt
        if r["number"] in out:
            continue   # 同号同项目多行（历史数据）取首行
        out[r["number"]] = disp
    # R112h/R113b 最终回退（增量补齐）：单人拆项时部分选手在此 project 无报名行（如 1406 只有
    # P06 双人行但参加 P14-P17 单人场）——精确/前缀命中的行集之外，用全赛事姓名按号补齐
    # （背号一人一号 name 可信；partner 跨项目不可信，只显本人）。
    if project_code is not None:
        name_by_num = {}
        for r in db.rows(conn.execute(
                "SELECT number, name FROM competitors WHERE competition_id=? AND name!=''", (competition_id,))):
            n0 = (r["name"] or "").strip()
            if n0 and r["number"] not in name_by_num:
                name_by_num[r["number"]] = n0
        for num0, n0 in name_by_num.items():
            if num0 not in out:
                out[num0] = n0
    return out




def _read_csv_body(raw: bytes):
    text = raw.decode("utf-8-sig", errors="replace")
    reader = csv.reader(io.StringIO(text))
    rows = [r for r in reader if any(c.strip() for c in r)]
    if len(rows) < 2:
        raise HTTPException(status_code=400, detail="CSV 至少需要表头和一行数据")
    header = [h.strip() for h in rows[0]]
    return header, rows[1:]


def _col(header_map, *names):
    for n in names:
        if n in header_map:
            return header_map[n]
    return None


@app.post("/api/events/{competition_id}/imports/file")
async def api_import_file(competition_id: int, request: Request = None):
    """R81 文件导入端点：xlsx（报名总表，读第一个工作表）或 CSV，base64 上传，统一走 api_import 同款解析。"""
    require_admin(request)
    _comp_or_404(competition_id)
    try:
        body = await request.json()
    except Exception:
        raise HTTPException(status_code=400, detail="请求体须为 JSON")
    import base64 as _b64
    kind = str(body.get("kind") or "competitors")
    try:
        raw = _b64.b64decode(str(body.get("data_b64") or ""))
    except Exception:
        raise HTTPException(status_code=400, detail="文件数据无效")
    if not raw:
        raise HTTPException(status_code=400, detail="文件为空")
    if raw[:4] == b"PK\x03\x04":   # xlsx（zip 容器）
        try:
            import openpyxl
            wb = openpyxl.load_workbook(io.BytesIO(raw), read_only=True, data_only=True)
            ws = wb.worksheets[0]
            rows = [[("" if c is None else str(c).strip()) for c in row]
                    for row in ws.iter_rows(values_only=True)]
        except HTTPException:
            raise
        except Exception as e:
            raise HTTPException(status_code=400, detail="Excel 解析失败：" + str(e)[:80])
        rows = [r for r in rows if any(x for x in r)]
        if len(rows) < 2:
            raise HTTPException(status_code=400, detail="表格至少需要表头和一行数据")
        buf = io.StringIO()
        w = csv.writer(buf)
        for r in rows:
            w.writerow(r)
        header, data_rows = _read_csv_body(buf.getvalue().encode("utf-8-sig"))
    else:
        header, data_rows = _read_csv_body(raw)
    conn = db.get_db()
    count, problems = _import_rows_impl(conn, competition_id, kind, header, data_rows)
    conn.commit()
    sse.bus.publish(competition_id, "schedule_changed")
    # R102：不再自动生成旧默认赛程——v4 工作流下由「项目管理」页生成，避免「赛程已就绪」误判
    resp = {"ok": True, "imported": count, "problems": problems}
    if kind == "competitors" and count:
        resp["next_step"] = "报项已导入——到「项目管理」页设置参数生成赛程"
    return resp


_CSV_TEMPLATES = {
    # R81 唯一格式：报名总表（表头驱动解析；项目名称列用于自动赛程的场次名与导出）
    "competitors": [["项目编号", "项目名称", "背番号", "选手姓名", "选手身份", "选手单位",
                     "搭档姓名", "搭档身份", "搭档单位"],
                    ["P01", "新人组平四单项", "101", "张三", "新生", "北京舞蹈学院", "李四", "新生", "北京舞蹈学院"],
                    ["P01", "新人组平四单项", "102", "王五", "新生", "上海体育大学", "", "", ""],
                    ["P02", "老带新组伦巴单项", "103", "赵六", "老带新", "北京舞蹈学院", "钱七", "新生", "中央民族大学"]],
    "judges": [["姓名", "单位"],
               ["王裁判", "北京舞蹈学院"],
               ["李裁判", ""]],
    "schedule": [["场次编号", "场次名称", "项目编号", "轮次", "舞种", "评分类型", "晋级人数", "团体计分", "参赛选手"],
                 ["S-CHA-R1", "恰恰初赛", "S-CHA", "1", "恰恰", "SKATING", "12", "标准", "101,102,103"],
                 ["S-CHA-R2", "恰恰决赛", "S-CHA", "2", "恰恰", "SKATING", "0", "标准", "101,102"]],
}


@app.get("/api/competition-events/{ceid}/export/pdf")
async def api_export_event_pdf(ceid: int, request: Request = None, type: str = "auto"):
    """R106 场次结果 PDF 导出（桌面版同格式，直接触发下载）：
    type=auto：非决赛 Mark 制场次导出 Mark 明细表（裁判×选手 √ 矩阵+小计），
    决赛/顺位场次导出名次表（排名/背番号/选手/单位/录取）。"""
    from collections import defaultdict as _dd
    from datetime import datetime as _dt
    require_admin(request)
    ev = _event_or_404(ceid)
    conn = db.get_db()
    comp = _comp_or_404(ev["competition_id"])
    dances = dances_of(ceid)
    res = load_results(ceid)
    if not res:
        raise HTTPException(status_code=400, detail="场次尚未计算，无结果可导出")
    from reportlab.lib.pagesizes import A4
    from reportlab.platypus import SimpleDocTemplate, Table, TableStyle, Paragraph, Spacer
    from reportlab.lib.styles import ParagraphStyle
    from reportlab.lib.enums import TA_CENTER, TA_LEFT
    from reportlab.lib import colors

    ok_font = _PdfFont.register()
    fname = "chinese" if ok_font else "Helvetica"
    buf = io.BytesIO()
    doc = SimpleDocTemplate(buf, pagesize=A4, leftMargin=40, rightMargin=40, topMargin=40, bottomMargin=40)
    title_style = ParagraphStyle("T", fontName=fname, fontSize=16, alignment=TA_CENTER, spaceAfter=12)
    normal_style = ParagraphStyle("N", fontName=fname, fontSize=10, alignment=TA_LEFT, spaceAfter=6)
    comp_name = comp["name"]
    ev_name = ev["name"]
    adv_n = ev["advancement_count"] or 0
    is_final = "决赛" in ev_name
    kind = type if type != "auto" else ("mark" if ("Mark制" in (ev["scoring_type"] or "") and not is_final) else "rank")

    disp_names = _display_names(conn, ev["competition_id"], ev["project_code"])

    def comp_info(num):
        # R130c：姓名统一走 _display_names（双人=「张三 / 李四」；单人拆项回退只显本人）；单位单独查
        r = conn.execute(
            "SELECT unit FROM competitors WHERE competition_id=? AND number=? AND project_code=?",
            (ev["competition_id"], str(num), ev["project_code"])).fetchone()
        if not r:
            r = conn.execute(
                "SELECT unit FROM competitors WHERE competition_id=? AND number=?",
                (ev["competition_id"], str(num))).fetchone()
        return (disp_names.get(str(num), ""), (r["unit"] or "") if r else "")

    story = []
    if kind == "mark":
        t_head = ev_name if ("Mark制" in (ev["scoring_type"] or "") and not is_final) else comp_name + " - " + ev_name
        story.append(Paragraph(t_head + " 详细评分表", title_style))
        story.append(Spacer(1, 12))
        records = db.rows(conn.execute(
            "SELECT judge_code, competitor_number, dance_name, mark FROM score_records WHERE event_id=? ORDER BY id", (ceid,)))
        by_dance = _dd(lambda: _dd(dict))
        for r0 in records:
            by_dance[r0["dance_name"]][str(r0["competitor_number"])][r0["judge_code"]] = r0
        ev_full = _event_or_404(ceid)
        judges, _used = _event_judges(ev_full, ev["competition_id"])
        def num_key(n):
            return (len(str(n)), str(n))
        for d in dances:
            drec = by_dance.get(d)
            if not drec:
                continue
            story.append(Paragraph("舞种: " + d, ParagraphStyle("H", fontName=fname, fontSize=13, spaceAfter=6)))
            overall_by_num = {str(r0["competitor_number"]): r0 for r0 in res.get("overall_results", [])}
            rows = [["排名", "背番号", "选手"] + judges + ["小计", "晋级"]]
            for num in sorted(drec.keys(), key=num_key):
                rank = ""
                for r0 in res["dance_results"].get(d, []):
                    if str(r0["competitor_number"]) == num:
                        rank = r0["rank"]
                        break
                nm, _un = comp_info(num)
                row = [str(rank), str(num), nm or "选手" + str(num)]
                ticks = 0
                for j in judges:
                    rec = drec.get(num, {}).get(j)
                    if rec is not None and rec["mark"]:
                        row.append("√")
                        ticks += 1
                    else:
                        row.append("")
                row.append(str(ticks))
                ov = overall_by_num.get(num)
                row.append("√" if (ov and (ov.get("advancement_status") or (
                    adv_n and is_final and int(ov["rank"]) <= adv_n))) else "")
                rows.append(row)
            table = Table(rows, colWidths=[40, 55] + [38] * len(judges) + [45, 42, 130])
            table.setStyle(TableStyle([
                ("BACKGROUND", (0, 0), (-1, 0), colors.lightgrey),
                ("ALIGN", (0, 0), (-1, -1), "CENTER"),
                ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
                ("FONTNAME", (0, 0), (-1, -1), fname),
                ("FONTSIZE", (0, 0), (-1, 0), 11),
                ("FONTSIZE", (0, 1), (-1, -1), 10),
                ("GRID", (0, 0), (-1, -1), 1, colors.black),
                ("LINEBELOW", (0, 0), (-1, 0), 2, colors.black),
            ]))
            story.append(table)
            story.append(Spacer(1, 10))
        story.append(Spacer(1, 10))
        story.append(Paragraph("生成时间: " + _dt.now().strftime("%Y-%m-%d %H:%M:%S"), normal_style))
    else:
        hdr_label = "晋级" if ("Mark制" in (ev["scoring_type"] or "") and not is_final) else "录取"
        t_head = ev_name if ("Mark制" in (ev["scoring_type"] or "") and not is_final) else comp_name + " - " + ev_name
        story.append(Paragraph(t_head, title_style))
        story.append(Spacer(1, 12))
        rows = [["排名", "背番号", "选手", "单位", hdr_label]]
        for r0 in sorted(res["overall_results"], key=lambda x: x["rank"]):
            num = str(r0["competitor_number"])
            nm, un = comp_info(num)
            if not nm:
                nm = "选手" + num
            if adv_n > 0:
                adv_txt = "√" if int(r0["rank"]) <= adv_n else ""
            else:
                adv_txt = "√" if r0.get("advancement_status") else ""
            rows.append([str(r0["rank"]), num, nm, un, adv_txt])
        table = Table(rows, colWidths=[50, 70, 150, 150, 95])
        table.setStyle(TableStyle([
            ("BACKGROUND", (0, 0), (-1, 0), colors.lightgrey),
            ("ALIGN", (0, 0), (-1, -1), "CENTER"),
            ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
            ("FONTNAME", (0, 0), (-1, 0), fname),
            ("FONTSIZE", (0, 0), (-1, 0), 12),
            ("FONTNAME", (0, 1), (-1, -1), fname),
            ("FONTSIZE", (0, 1), (-1, -1), 10),
            ("GRID", (0, 0), (-1, -1), 1, colors.black),
            ("LINEBELOW", (0, 0), (-1, 0), 2, colors.black),
        ]))
        story.append(table)
        story.append(Spacer(1, 12))
        story.append(Paragraph("生成时间: " + _dt.now().strftime("%Y-%m-%d %H:%M:%S"), normal_style))

    doc.build(story)
    pdf = buf.getvalue()
    fname_dl = "{0}-{1}.pdf".format(ev["code"], "mark明细表" if kind == "mark" else "名次表")
    return Response(pdf, media_type="application/pdf",
                    headers={"Content-Disposition": "attachment; filename*=UTF-8''" + urllib.parse.quote(fname_dl)})


class _PdfFont:
    """R106 PDF 中文字体（桌面版同款路径列表 + 用户字体目录），惰性注册。"""
    _done = False

    @classmethod
    def register(cls):
        if cls._done:
            return True
        paths = [
            os.path.expanduser("~/.fonts/wqy-zenhei.ttc"),
            "/System/Library/Fonts/PingFang.ttc",
            "/System/Library/Fonts/STHeiti Light.ttc",
            "/usr/share/fonts/truetype/wqy/wqy-zenhei.ttc",
            "C:/Windows/Fonts/simhei.ttf",
        ]
        from reportlab.pdfbase import pdfmetrics
        from reportlab.pdfbase.ttfonts import TTFont
        for p in paths:
            if os.path.exists(p):
                try:
                    if p.endswith(".ttc"):
                        pdfmetrics.registerFont(TTFont("chinese", p, subfontIndex=0))
                    else:
                        pdfmetrics.registerFont(TTFont("chinese", p))
                    cls._done = True
                    return True
                except Exception:
                    continue
        return False


@app.post("/api/events/{competition_id}/imports/schedule-full")
async def api_import_schedule_full(competition_id: int, request: Request = None):
    """R105 场次总表直接导入（替换式）：CSV 列——场次,项目序号,项目名称,轮次,背番号,选手姓名,选手单位,
    选手身份,搭档姓名,搭档单位,搭档身份,评分类型,晋级人数,团体计分,时间。
    全部场次须为 pending（有评分/已发布 → 409）。按 项目序号+项目名称 聚合成场次重建：events/event_dances/
    event_competitors 全量替换（run_seq=场次号），选手 upsert（背番号缺失则新建）。"""
    require_admin(request)
    _comp_or_404(competition_id)
    raw = await request.body()
    header, data_rows = _read_csv_body(raw)
    h = {name.strip(): i for i, name in enumerate(header)}
    need = ["场次", "项目序号", "项目名称", "背番号", "选手姓名", "选手单位", "评分类型", "晋级人数", "团体计分"]
    missing = [c for c in need if c not in h]
    if missing:
        raise HTTPException(status_code=400, detail="缺少列: " + ",".join(missing))
    conn = db.get_db()
    # 前置检查：全部场次 pending
    non_pending = db.rows(conn.execute(
        "SELECT code, status FROM events WHERE competition_id=? AND status!='pending' LIMIT 3",
        (competition_id,)))
    if non_pending:
        raise HTTPException(status_code=409,
                            detail="存在非待赛场次（%s…）——请先撤回/退回/清理后再导入" % non_pending[0]["code"])
    # 聚合行 → 场次（key=场次号，保持每场一致的 项目/名称/轮次/类型/晋级/团体计分/时间）
    groups = {}
    order = []
    for r in data_rows:
        get = lambda c: (r[h[c]].strip() if h.get(c) is not None and h[c] < len(r) else "")
        seq = get("场次")
        if not seq or not get("项目序号") or not get("背番号"):
            continue
        key = int(seq)
        if key not in groups:
            groups[key] = {"proj": get("项目序号"), "name": get("项目名称"), "round": int(get("轮次") or 1),
                           "styp": get("评分类型") or "顺位法", "adv": int(get("晋级人数") or 0),
                           "tmode": get("团体计分") or "standard", "time": get("时间"), "rows": []}
            order.append(key)
        groups[key]["rows"].append({
            "num": get("背番号"), "name": get("选手姓名"), "unit": get("选手单位"),
            "role": get("选手身份") or "", "partner": get("搭档姓名") or "",
            "partner_unit": get("搭档单位") or "", "partner_role": get("搭档身份") or ""})
    if not groups:
        raise HTTPException(status_code=400, detail="未解析到任何场次行")
    styp_map = {"顺位法": "顺位法", "Mark制": "Mark制", "评分制": "评分制"}
    tmode_ok = {"standard", "freshman_half", "exclude"}
    # 选手 upsert + 场次重建
    known = {c["number"] for c in db.rows(conn.execute(
        "SELECT number FROM competitors WHERE competition_id=?", (competition_id,)))}
    for seq in order:
        g = groups[seq]
        for p in g["rows"]:
            if p["num"] not in known:
                conn.execute(
                    "INSERT INTO competitors(competition_id, number, project_code, name, unit, role, partner, partner_unit, partner_role) "
                    "VALUES(?,?,?,?,?,?,?,?,?)",
                    (competition_id, p["num"], g["proj"], p["name"], p["unit"], p["role"], p["partner"], p["partner_unit"], p["partner_role"]))
                known.add(p["num"])
    # 清空全部旧场次（含关联）
    for ev in db.rows(conn.execute("SELECT id FROM events WHERE competition_id=?", (competition_id,))):
        conn.execute("DELETE FROM score_records WHERE event_id=?", (ev["id"],))
        conn.execute("DELETE FROM results WHERE event_id=?", (ev["id"],))
        conn.execute("DELETE FROM event_dances WHERE event_id=?", (ev["id"],))
        conn.execute("DELETE FROM event_competitors WHERE event_id=?", (ev["id"],))
    conn.execute("DELETE FROM events WHERE competition_id=?", (competition_id,))
    # 重建
    created = 0
    styp_fix = {"顺位法": "顺位法", "Mark制": "Mark制", "评分制": "评分制"}
    # 同项目同轮多场 → 场标 A/B/C（heat 计数按 项目+轮次 分组，按场次号顺序）
    heat_count = {}
    code_by_seq = {}
    for seq in order:
        g = groups[seq]
        hk = (g["proj"], g["round"])
        heat_count[hk] = heat_count.get(hk, 0) + 1
        n_same = sum(1 for s2 in order if (groups[s2]["proj"], groups[s2]["round"]) == hk)
        label = (chr(ord("A") + heat_count[hk] - 1)) if n_same > 1 else ""
        code_by_seq[seq] = "{0}-R{1}{2}".format(g["proj"], g["round"], label)
    for seq in order:
        g = groups[seq]
        styp = styp_fix.get(g["styp"], "顺位法")
        tmode = g["tmode"] if g["tmode"] in tmode_ok else "standard"
        round_names = {1: "第1轮", 2: "第2轮", 3: "第3轮", 4: "第4轮"}
        cur = conn.execute(
            "INSERT INTO events(competition_id, code, name, project_code, round, scoring_type, advancement_count, team_mode, run_seq) "
            "VALUES(?,?,?,?,?,?,?,?,?)",
            (competition_id, code_by_seq[seq],
             "{0} {1}".format(_strip_round_suffix(g["name"]), round_names.get(g["round"], "")), g["proj"], g["round"],
             styp, g["adv"], tmode, seq))
        eid = cur.lastrowid
        # 舞种：按项目名推断（复用 _infer_dances 逻辑内联）
        pname = g["name"]
        for k, dname in enumerate(_infer_dances(pname)):
            conn.execute("INSERT INTO event_dances(event_id, name, ord) VALUES(?,?,?)", (eid, dname, k))
        for p in g["rows"]:
            conn.execute("INSERT OR IGNORE INTO event_competitors(event_id, competitor_number) VALUES(?,?)", (eid, p["num"]))
        created += 1
    conn.commit()
    _audit(_actor_name(_session(request)), "schedule_import", "comp:{0}".format(competition_id),
           "场次总表导入：{0} 场 / {1} 条上场记录".format(created, sum(len(g["rows"]) for g in groups.values())),
           _client_ip(request))
    sse.bus.publish(competition_id, "schedule_changed")
    return {"ok": True, "events": created, "entries": sum(len(g["rows"]) for g in groups.values())}


@app.post("/api/events/{competition_id}/imports/{kind}")
async def api_import(competition_id: int, kind: str, request: Request = None):
    require_admin(request)
    _comp_or_404(competition_id)
    raw = await request.body()
    header, data_rows = _read_csv_body(raw)
    conn = db.get_db()
    count, problems = _import_rows_impl(conn, competition_id, kind, header, data_rows)
    conn.commit()
    sse.bus.publish(competition_id, "schedule_changed")
    resp = {"ok": True, "imported": count, "problems": problems}
    if kind == "competitors" and count:
        resp["next_step"] = "报项已导入——到「项目管理」页设置参数生成赛程"
    return resp


def _import_rows_impl(conn, competition_id, kind, header, data_rows):
    """R81：从 api_import 提取的解析核心（header 驱动），CSV 与 xlsx 文件端点共用。"""
    h = {name: i for i, name in enumerate(header)}
    count, problems = 0, []

    if kind == "competitors":
        # R158：界面统一「背号」后，自填 CSV 也接受「背号」列名（模板仍是「背番号」）
        i_num, i_name = _col(h, "背番号", "背号", "number"), _col(h, "姓名", "选手姓名", "name")
        i_unit, i_proj = _col(h, "学校/单位", "单位", "选手单位", "unit"), _col(h, "项目编号", "project")
        i_pname = _col(h, "项目名称", "project_name")
        i_partner = _col(h, "搭档姓名", "搭档", "partner")
        i_punit = _col(h, "搭档单位", "搭档学校", "partner_unit")
        i_role = _col(h, "选手身份", "身份", "role")
        i_prole = _col(h, "搭档身份", "partner_role")
        if i_num is None:
            raise HTTPException(status_code=400, detail="缺少列：背番号")

        # R88 第一遍：解析上传文件为快照字典（同键后行覆盖前行）。报项总表是唯一事实——
        # 导入为全量快照对齐：上传后，库中不在快照内的旧报项（如改号前的旧背号）将被移除。
        snap = {}          # (proj, num) -> 行数据
        person_seen = {}   # (proj, 姓名, 搭档) -> num（同人改号检测）
        no_partner = {}
        for r in data_rows:
            num = r[i_num].strip()
            if not num:
                continue
            proj = (r[i_proj].strip() if i_proj is not None and i_proj < len(r) else "")
            nm = r[i_name].strip() if i_name is not None and i_name < len(r) else ""
            pt = r[i_partner].strip() if i_partner is not None and i_partner < len(r) else ""
            pu = r[i_punit].strip() if i_punit is not None and i_punit < len(r) else ""
            rl = r[i_role].strip() if i_role is not None and i_role < len(r) else ""
            prl = r[i_prole].strip() if i_prole is not None and i_prole < len(r) else ""
            unit = r[i_unit].strip() if i_unit is not None and i_unit < len(r) else ""
            key = (proj, num)
            if key in snap:
                problems.append("文件内重复行：{0} 背号 {1} 出现多次，已保留最后一次".format(proj, num))
            pn = r[i_pname].strip() if i_pname is not None and i_pname < len(r) else ""
            snap[key] = {"proj": proj, "num": num, "nm": nm, "pt": pt, "pu": pu, "pn": pn,
                         "unit": unit, "rl": rl, "prl": prl}
            if nm:
                pk = (proj, nm, pt)
                if pk in person_seen and person_seen[pk] != num:
                    problems.append("疑似同人改号：{0} {1}（{2}）同时出现背号 {3} 与 {4}，已保留 {4}".format(
                        proj, nm, pt or "无搭档", person_seen[pk], num))
                    old_key = (proj, person_seen[pk])
                    if old_key in snap and old_key != key:
                        del snap[old_key]   # 同人改号：文件内旧行移除，保留新背号
                person_seen[pk] = num
            if not pt:
                no_partner[num] = nm

        # R88 第二遍：写入快照 + 项目名称 upsert + 移除库中不在快照内的旧报项（充分去重）
        # R160 参赛形式推断：有搭档行=双人；全部为 T 编号=集体；名称含集体/队列/团体舞=集体；
        # 其余=单人。只填补空缺（COALESCE 语义），不覆盖管理员手动设置。
        proj_rows = {}
        for key, v in snap.items():
            if v["proj"]:
                proj_rows.setdefault(v["proj"], []).append(v)
        proj_form = {}
        for pc, lst in proj_rows.items():
            if any(v["pt"] for v in lst):
                proj_form[pc] = "double"
            elif all((v["num"] or " ").upper().startswith("T") for v in lst):
                proj_form[pc] = "group"
            else:
                nm_all = "".join((v.get("pn") or "") for v in lst)
                proj_form[pc] = "group" if any(k in nm_all for k in ("队列舞", "团体舞", "集体舞", "集体")) else "single"
        for key, v in snap.items():
            conn.execute(
                "INSERT OR REPLACE INTO competitors(competition_id, number, project_code, name, partner, partner_unit, unit, role, partner_role) VALUES(?,?,?,?,?,?,?,?,?)",
                (competition_id, v["num"], v["proj"], v["nm"], v["pt"], v["pu"], v["unit"], v["rl"], v["prl"]))
            pn_c = _clean_round_words(v.get("pn") or "")
            if pn_c and v["proj"]:
                conn.execute("INSERT INTO projects(competition_id, code, name, pform) VALUES(?,?,?,?) "
                             "ON CONFLICT(competition_id, code) DO UPDATE SET name=excluded.name, "
                             "pform=CASE WHEN COALESCE(projects.pform,'')='' THEN excluded.pform ELSE projects.pform END",
                             (competition_id, v["proj"], pn_c, proj_form.get(v["proj"], "single")))
        existing = db.rows(conn.execute(
            "SELECT number, project_code FROM competitors WHERE competition_id=?", (competition_id,)))
        removed = []
        for r in existing:
            if (r["project_code"], r["number"]) not in snap:
                conn.execute("DELETE FROM competitors WHERE competition_id=? AND project_code=? AND number=?",
                             (competition_id, r["project_code"], r["number"]))
                removed.append("{0}/{1}".format(r["project_code"], r["number"]))
        if removed:
            preview = "、".join(removed[:8])
            more = " 等 {0} 项".format(len(removed)) if len(removed) > 8 else ""
            problems.append("已按上传总表全量对齐：移除不在表中的旧报项 {0} 条（{1}{2}）——含改号前的旧背号".format(
                len(removed), preview, more))
            ev_ids = [r["id"] for r in db.rows(conn.execute(
                "SELECT id FROM events WHERE competition_id=? AND status='pending'", (competition_id,)))]
            for eid in ev_ids:
                for t in removed:
                    gn = t.split("/")[1]
                    conn.execute("DELETE FROM event_competitors WHERE event_id=? AND competitor_number=?",
                                 (eid, gn))
            if ev_ids:
                problems.append("待赛场次上场名单中的幽灵背号已同步移除")
            problems.append("报项较此前有变化——请到「赛程编排」页使用『按报项生成默认赛程』同步上场名单（会按新人数重拆预赛/决赛）")
        count = len(snap)
        if no_partner:
            preview = "、".join("{0} {1}".format(n, m) for n, m in list(no_partner.items())[:8])
            more = " 等 {0} 行".format(len(no_partner)) if len(no_partner) > 8 else ""
            problems.append("未填搭档（单人项目可忽略；双人项目请补齐后重新导入，背号不变即可覆盖）：{0}{1}".format(preview, more))
    elif kind == "judges":
        # R81 极简格式：姓名必填，编号可省略（自动 J1..Jn 续号），单位可选
        i_id, i_name = _col(h, "裁判ID", "裁判 ID", "judge"), _col(h, "姓名", "name")
        i_unit = _col(h, "单位", "学校/单位", "unit")
        if i_name is None:
            raise HTTPException(status_code=400, detail="缺少列：姓名")
        seq = conn.execute("SELECT COUNT(*) c FROM judges WHERE competition_id=?",
                           (competition_id,)).fetchone()["c"]
        for r in data_rows:
            nm = r[i_name].strip() if i_name is not None and i_name < len(r) else ""
            if not nm:
                continue
            code = r[i_id].strip() if i_id is not None and i_id < len(r) else ""
            if not code:
                seq += 1
                code = "J{0}".format(seq)
            unit = r[i_unit].strip() if i_unit is not None and i_unit < len(r) else ""
            conn.execute("INSERT INTO judges(competition_id, code, name, unit) VALUES(?,?,?,?) "
                         "ON CONFLICT(competition_id, code) DO UPDATE SET name=excluded.name, unit=excluded.unit",
                         (competition_id, code, nm, unit))
            count += 1
    elif kind == "schedule":
        # R71 一致性：参赛选手列引用的背号必须已在选手库——坏号不入上场名单（防幽灵号），
        # 场次仍创建，problems 逐行提示（补导选手后重传赛程即可）
        known_numbers = {r["number"] for r in db.rows(conn.execute(
            "SELECT number FROM competitors WHERE competition_id=?", (competition_id,)))}
        i_code = _col(h, "场次编号", "code")
        i_name, i_proj = _col(h, "场次名称", "name"), _col(h, "项目编号", "project")
        i_round, i_dance = _col(h, "轮次", "round"), _col(h, "舞种", "dances")
        i_type = _col(h, "评分类型", "scoring_type")
        i_adv = _col(h, "晋级人数", "advancement_count")
        i_tmode = _col(h, "团体计分", "team_mode")
        i_comps = _col(h, "参赛选手", "competitors")
        if i_code is None or i_round is None:
            raise HTTPException(status_code=400, detail="缺少列：场次编号/轮次")
        for r in data_rows:
            code = r[i_code].strip()
            if not code:
                continue
            rnd = int(r[i_round].strip() or 1)
            proj = r[i_proj].strip() if i_proj is not None and i_proj < len(r) else ""
            # R57 结构化解析：轮次之后的多值区（舞种… 评分类型 晋级人数 参赛选手…）
            # 在 Excel 导出的未加引号 CSV 里会各自溢出成多列，无法按列号取值——
            # 以「评分类型枚举值」为锚点切分：锚点前=舞种（可多个），锚点=评分类型，
            # 其后依次为 晋级人数、参赛选手（可多个）。
            tail = [x.strip() for x in ",".join(r[i_dance:]).replace("，", ",").split(",") if x.strip()] \
                if i_dance is not None and i_dance < len(r) else []
            stype_idx = next((k for k, v in enumerate(tail)
                              if v.upper() in ("SKATING", "MARK", "SCORE")), None)
            tmode_raw = (r[i_tmode].strip() if i_tmode is not None and i_tmode < len(r) else "")
            if stype_idx is not None:
                # 结构化切分（多值列溢出场景）：锚点后依次 晋级人数、团体计分（可选）、参赛选手…
                dances = tail[:stype_idx]
                styp = {"SKATING": "顺位法", "MARK": "Mark制", "SCORE": "评分制"}[tail[stype_idx].upper()]
                rest = tail[stype_idx + 1:]
                adv = int(rest[0]) if rest and rest[0].isdigit() else 0
                rest = rest[1:]
                if rest and rest[0] and not rest[0].isdigit():
                    tmode_raw = rest[0]   # 团体计分列溢出到多值区（标准/老带新）
                    rest = rest[1:]
                comps = rest
            else:
                # 无锚点：未溢出的行按列位置解析（兼容旧口径：中文/未知评分类型落 Mark制）
                styp = (r[i_type].strip().upper() if i_type is not None and i_type < len(r) else "SKATING")
                styp = {"SKATING": "顺位法", "MARK": "Mark制", "SCORE": "评分制"}.get(styp, "Mark制")
                dances = ([r[i_dance].strip()] if r[i_dance].strip() else []) \
                    if i_dance is not None and i_dance < len(r) else []
                adv = int(r[i_adv].strip()) if i_adv is not None and i_adv < len(r) and r[i_adv].strip().isdigit() else 0
                comps = [x.strip() for x in (r[i_comps] if i_comps is not None and i_comps < len(r) else "")
                         .replace("，", ",").split(",") if x.strip()]
            conn.execute("INSERT OR IGNORE INTO projects(competition_id, code, name, dances) VALUES(?,?,?,?)",
                         (competition_id, proj, proj, ",".join(_infer_dances(proj))))
            # R73：tmode_raw 已在多值区解析时确定（团体计分列或溢出吞出）——此处不得重复赋值覆盖
            tmode = "freshman_half" if ("老带新" in tmode_raw or tmode_raw == "freshman_half") else "standard"
            cur = conn.execute(
                "INSERT OR IGNORE INTO events(competition_id, code, name, project_code, round, scoring_type, advancement_count, team_mode)"
                " VALUES(?,?,?,?,?,?,?,?)",
                (competition_id, code,
                 r[i_name].strip() if i_name is not None and i_name < len(r) else code,
                 proj, rnd, styp, adv, tmode))
            # R71：INSERT OR IGNORE 被忽略（重传同场次）时 lastrowid 是连接上一次插入的 rowid
            # （可能是 judges/competitors 的），不能信任——显式回查为准（重导幂等的正确路径）
            row = conn.execute("SELECT id FROM events WHERE competition_id=? AND code=?",
                               (competition_id, code)).fetchone()
            ev_id = row["id"] if row else cur.lastrowid
            if row:
                conn.execute("UPDATE events SET team_mode=? WHERE id=?", (tmode, ev_id))   # 重导同步计分模式
            for k, dname in enumerate(dances):
                conn.execute("INSERT INTO event_dances(event_id, name, ord) VALUES(?,?,?)", (ev_id, dname, k))
            if rnd == 1:
                conn.execute("DELETE FROM event_competitors WHERE event_id=?", (ev_id,))
                ghost = [n for n in comps if n not in known_numbers]
                if ghost:
                    problems.append("场次 {0}：参赛选手背号不在选手库，已跳过：{1}".format(code, ",".join(ghost)))
                for num in comps:
                    if num in known_numbers:
                        conn.execute("INSERT OR IGNORE INTO event_competitors(event_id, competitor_number) VALUES(?,?)",
                                     (ev_id, num))
            count += 1
    else:
        raise HTTPException(status_code=400, detail="未知导入类型")
    return count, problems


def _maybe_auto_schedule(conn, competition_id):
    """R81：报项导入后赛程为空则自动生成默认编排；已有赛程则不动（管理员赛程页可手动重建）。"""
    n = conn.execute("SELECT COUNT(*) c FROM events WHERE competition_id=?",
                     (competition_id,)).fetchone()["c"]
    if n:
        return None
    return _auto_schedule(conn, competition_id, replace=False)


def _auto_schedule(conn, competition_id, replace=False):
    """R81 按报项自动生成默认赛程：单人/双人项目 ≤7 人单场决赛（顺位法）；8 人及以上预赛（Mark制、晋级 8）+ 决赛（顺位法）。
    R158：集体项目（pform=group，团体舞/队列舞）无顺位概念——全程用「评分制」（预赛打分取前 N 晋级）。
    场次名取报项里的项目名称（projects 表），舞种默认华尔兹（管理员可在赛程编排调整）。
    replace=True 重建：仅当全部场次待赛（未开场/未发布）时允许。"""
    evs = db.rows(conn.execute("SELECT id, status FROM events WHERE competition_id=?", (competition_id,)))
    if evs:
        if not replace:
            raise HTTPException(status_code=400, detail="已有赛程；如需按报项重建请确认覆盖")
        if any(e["status"] != "pending" for e in evs):
            raise HTTPException(status_code=409, detail="存在已开场/已发布场次，不能重建赛程（先退回并清理）")
        for e in evs:
            conn.execute("DELETE FROM event_dances WHERE event_id=?", (e["id"],))
            conn.execute("DELETE FROM event_competitors WHERE event_id=?", (e["id"],))
        conn.execute("DELETE FROM events WHERE competition_id=?", (competition_id,))
    projs = db.rows(conn.execute(
        "SELECT DISTINCT c.project_code AS code, p.name AS name, p.pform AS pform FROM competitors c "
        "LEFT JOIN projects p ON p.competition_id=c.competition_id AND p.code=c.project_code "
        "WHERE c.competition_id=? ORDER BY c.project_code", (competition_id,)))
    known = {r["number"] for r in db.rows(conn.execute(
        "SELECT number FROM competitors WHERE competition_id=?", (competition_id,)))}
    created = 0
    for p in projs:
        code = p["code"]
        if not code:
            continue
        nums = sorted({r["number"] for r in db.rows(conn.execute(
            "SELECT number FROM competitors WHERE competition_id=? AND project_code=?",
            (competition_id, code)))}, key=lambda x: (len(x), x))
        pname = _clean_round_words((p["name"] or "").strip()) or code
        # R158：参赛形式决定默认计分制——集体项目没有「名次顺位」语义，统一评分制
        group_styp = "评分制" if (p["pform"] or "") == "group" else None
        if group_styp:
            plan = ([("R1", "预赛", group_styp, 8, nums), ("R2", "决赛", group_styp, 0, [])]
                    if len(nums) >= 8 else [("R1", "决赛", group_styp, 0, nums)])
        else:
            plan = ([("R1", "预赛", "Mark制", 8, nums), ("R2", "决赛", "顺位法", 0, [])]
                    if len(nums) >= 8 else [("R1", "决赛", "顺位法", 0, nums)])
        for suffix, rnd_name, styp, adv, roster in plan:
            cur = conn.execute(
                "INSERT INTO events(competition_id, code, name, project_code, round, scoring_type, advancement_count, team_mode) "
                "VALUES(?,?,?,?,?,?,?, 'standard')",
                (competition_id, "{0}-{1}".format(code, suffix),
                 "{0} {1}".format(pname, rnd_name), code, int(suffix[1]), styp, adv))
            for k, dname in enumerate(_infer_dances(pname)):
                conn.execute("INSERT INTO event_dances(event_id, name, ord) VALUES(?,?,?)", (cur.lastrowid, dname, k))
            if roster:   # 预赛/单场决赛带全名单；多轮制的决赛轮留空（晋级确认后自动回填）
                for n in roster:
                    if n in known:
                        conn.execute("INSERT OR IGNORE INTO event_competitors(event_id, competitor_number) VALUES(?,?)",
                                     (cur.lastrowid, n))
            created += 1
    return created


@app.post("/api/events/{competition_id}/schedule/auto")
async def api_schedule_auto(competition_id: int, request: Request = None):
    """R81 按报项自动生成默认赛程（replace=true 重建，仅全部待赛时可）。"""
    s = require_admin(request)
    _comp_or_404(competition_id)
    try:
        body = await request.json()
    except Exception:
        body = {}
    conn = db.get_db()
    created = _auto_schedule(conn, competition_id, replace=bool(body.get("replace")))
    conn.commit()
    if created:   # R81 重建是破坏性动作（清出场序/舞种/计分模式）——必须留痕
        _audit(_actor_name(s), "schedule_auto", "comp:{0}".format(competition_id),
               "按报项生成默认赛程 {0} 场{1}".format(created, "（覆盖重建）" if body.get("replace") else ""),
               _client_ip(request))
    sse.bus.publish(competition_id, "schedule_changed")
    return {"ok": True, "created": created}


@app.get("/api/templates/{kind}")
async def api_template(kind: str):
    """CSV 导入模板下载（P2 快赢）：competitors/judges/schedule，
    表头与 api_import 解析列一致，含 2 行示例，Content-Disposition 触发下载。"""
    rows = _CSV_TEMPLATES.get(kind)
    if not rows:
        raise HTTPException(status_code=404, detail="未知模板类型")
    buf = io.StringIO()
    w = csv.writer(buf)
    for r in rows:
        w.writerow(r)
    return PlainTextResponse(
        buf.getvalue(), media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": 'attachment; filename="template-{0}.csv"'.format(kind)})


def _require_active_event(ceid):
    ev = _event_or_404(ceid)
    comp = _comp_or_404(ev["competition_id"])
    if not comp["active"] and not comp.get("is_trial"):
        raise HTTPException(status_code=400, detail="赛事未激活，无法操作场次")
    return ev, comp


@app.post("/api/competition-events/{ceid}/open")
async def api_open(ceid: int, request: Request = None):
    # R112f 主持人可开赛：admin（含赛事管理员）或 host；marshal 仅检录不可开赛
    s = require_staff(request, None)
    if s["role"] not in ("host", "admin"):
        raise HTTPException(status_code=403, detail="仅主持人或管理员可开赛")
    ev, comp = _require_active_event(ceid)
    body = await request.json()
    # roster 兼容数组与逗号字符串两种形态（A5：字符串此前被按字符拆分入库）
    raw_roster = body.get("roster") or []
    if isinstance(raw_roster, str):
        raw_roster = raw_roster.replace("，", ",").split(",")
    if not isinstance(raw_roster, list):
        raise HTTPException(status_code=422, detail="roster 须为背号数组或逗号分隔字符串")
    roster_list = [str(n).strip() for n in raw_roster if str(n).strip()]
    if not roster_list:
        raise HTTPException(status_code=400, detail="上场选手名单不能为空")
    known = {c["number"] for c in db.rows(db.get_db().execute(
        "SELECT number FROM competitors WHERE competition_id=?", (comp["id"],)))}
    unknown = [n for n in roster_list if n not in known]
    if unknown:
        raise HTTPException(status_code=400, detail="背号不在选手库中: " + ",".join(unknown[:5]))
    if dances_of(ev["id"]) == []:
        raise HTTPException(status_code=400, detail="场次未配置舞种，请检查赛程导入")
    conn = db.get_db()
    # R133 开赛名单归属校验：名单非空时，新增背号必须属于该场次项目（精确码/主干前缀
    # P01Z02→P01A/B/C 报名，或既有名单成员——单人拆项如 P14 的 1403/1406 靠既有名单兜底）。
    # comp21 事故：跨项目背号经 open 重写混入分组场次——既有名单存在时越界即拒。
    # 名单为空（评分制集体场等首开场景）→ 仅要求背号在选手库，审计留痕可追溯。
    existing = {r["competitor_number"] for r in db.rows(conn.execute(
        "SELECT competitor_number FROM event_competitors WHERE event_id=?", (ceid,)))}
    if existing:
        members = _project_member_numbers(conn, comp["id"], ev["project_code"]) | existing
        foreign = [n for n in roster_list if n not in members]
        if foreign:
            raise HTTPException(status_code=400, detail="背号不属于该项目报名/既有名单: " + ",".join(foreign[:8]))
    had_scores = bool(conn.execute(
        "SELECT 1 FROM score_records WHERE event_id=? LIMIT 1", (ceid,)).fetchone())
    if had_scores and not body.get("reset"):
        # R133 有评分数据的重开必须显式 reset=true（原为隐式清场——comp21 事故名单被静默重建）
        raise HTTPException(status_code=409,
                            detail="该场次已有评分/成绩数据。确认重开（清空该场评分/成绩并按此名单重建）请传 reset:true")
    if had_scores or body.get("reset"):
        # 重开（清空评分）= 全部重来，检录状态一并重置
        conn.execute("DELETE FROM event_competitors WHERE event_id=?", (ceid,))
        conn.execute("DELETE FROM score_records WHERE event_id=?", (ceid,))
        conn.execute("DELETE FROM results WHERE event_id=?", (ceid,))
    else:
        # 普通开启保留已有检录（检录员的确认不因主持人开场而作废），仅移除出名单者
        ph = ",".join("?" * len(roster_list))
        conn.execute(f"DELETE FROM event_competitors WHERE event_id=? AND competitor_number NOT IN ({ph})",
                     [ceid] + roster_list)
    for num in roster_list:
        conn.execute("INSERT OR IGNORE INTO event_competitors(event_id, competitor_number) VALUES(?,?)", (ceid, num))
    ds = dances_of(ceid)
    first_dance = ds[0] if ds else ""
    conn.execute("UPDATE events SET status='scoring', current_dance=? WHERE id=?", (first_dance, ceid))
    conn.commit()
    # R133 开赛补审计：roster 全量入审计（comp21 事故因 api_open 无审计而无法归因客户端）
    _audit(_actor_name(s), "event_open", "event:{0}".format(ceid),
           "{0} 开赛 roster={1}{2}".format(ev["code"], ",".join(roster_list),
                                           "（reset 清场重建）" if body.get("reset") else ""),
           _client_ip(request))
    sse.bus.publish(comp["id"], "competition_event_opened",
                    {"event_id": ceid, "roster": roster_list, "dance": first_dance})
    if first_dance:
        # R174y 舞种级开场：开赛即开放首舞，裁判页据此自动跳转
        sse.bus.publish(comp["id"], "dance_opened", {"event_id": ceid, "dance": first_dance})
    return {"ok": True, "roster": roster_list, "reset_scores": had_scores, "dance": first_dance}


def _open_event_core(conn, comp_id: int, ev, actor: str, ip: str, note: str = ""):
    """R174z 以既有名单开场并开放首舞（open-next / reopen 共用核心）。"""
    ds = dances_of(ev["id"])
    first_dance = ds[0] if ds else ""
    conn.execute("UPDATE events SET status='scoring', current_dance=? WHERE id=?",
                 (first_dance, ev["id"]))
    conn.commit()
    _audit(actor, "event_open", "event:{0}".format(ev["id"]),
           "{0} 开赛{1}{2}".format(ev["code"], "（" + note + "）" if note else "",
                                  " · 首舞 " + first_dance if first_dance else ""),
           ip)
    sse.bus.publish(comp_id, "competition_event_opened",
                    {"event_id": ev["id"], "dance": first_dance})
    if first_dance:
        sse.bus.publish(comp_id, "dance_opened", {"event_id": ev["id"], "dance": first_dance})
    return first_dance


@app.post("/api/events/{competition_id}/open-next")
async def api_open_next(competition_id: int, request: Request = None):
    """R174z 节奏控制·无脑模式：按场序一键开下一场（待赛且名单非空的最早场次；
    空名单的场次——如待晋级回填的决赛——自动跳过并在返回值中说明）。"""
    s = require_staff(request, None)
    if s["role"] not in ("host", "admin"):
        raise HTTPException(status_code=403, detail="仅主持人或管理员可开赛")
    comp = _comp_or_404(competition_id)
    conn = db.get_db()
    pend = db.rows(conn.execute(
        "SELECT * FROM events WHERE competition_id=? AND status='pending' "
        "ORDER BY COALESCE(run_seq, 9999), round, code", (competition_id,)))
    target, skipped = None, []
    for ev0 in pend:
        n = conn.execute("SELECT COUNT(*) c FROM event_competitors WHERE event_id=?",
                         (ev0["id"],)).fetchone()["c"]
        if n:
            target = ev0
            break
        skipped.append(ev0["code"])
    if not target:
        raise HTTPException(status_code=400,
                            detail="没有可开场的场次（{0} 场待赛均无上场名单——待晋级回填或未编排）".format(len(pend)) if pend
                            else "全部场次已开赛")
    roster_list = [r["competitor_number"] for r in db.rows(conn.execute(
        "SELECT competitor_number FROM event_competitors WHERE event_id=? ORDER BY id", (target["id"],)))]
    first_dance = _open_event_core(conn, competition_id, target, _actor_name(s), _client_ip(request),
                                   note="open-next" + ("；跳过空名单 " + ",".join(skipped) if skipped else ""))
    return {"ok": True, "opened": {"id": target["id"], "code": target["code"], "name": target["name"],
                                   "roster": len(roster_list), "dance": first_dance},
            "skipped": skipped}


@app.post("/api/events/{competition_id}/reopen")
async def api_reopen(competition_id: int, request: Request = None):
    """R174z 节奏控制·重开模式：清空某场评分/成绩（含已发布撤下）并重新进入评分。
    破坏性动作——前端两段确认，服务端要求 confirm=true 且总管理员/主持本赛可操作。"""
    s = require_staff(request, None)
    if s["role"] not in ("host", "admin"):
        raise HTTPException(status_code=403, detail="仅主持人或管理员可重开场次")
    comp = _comp_or_404(competition_id)
    body = await request.json()
    ceid = int(body.get("ceid") or 0)
    if not body.get("confirm"):
        raise HTTPException(status_code=400, detail="重开需二次确认（confirm=true）")
    ev = _event_or_404(ceid)
    if ev["competition_id"] != competition_id:
        raise HTTPException(status_code=400, detail="场次不属于该赛事")
    if ev["status"] == "pending":
        raise HTTPException(status_code=400, detail="场次尚未开赛，无需重开")
    conn = db.get_db()
    conn.execute("UPDATE events SET published=0 WHERE id=?", (ceid,))
    conn.execute("DELETE FROM score_records WHERE event_id=?", (ceid,))
    conn.execute("DELETE FROM results WHERE event_id=?", (ceid,))
    first_dance = _open_event_core(conn, competition_id, ev, _actor_name(s), _client_ip(request), note="重开（已清空评分与成绩）")
    return {"ok": True, "dance": first_dance}


@app.post("/api/competition-events/{ceid}/open-dance")
async def api_open_dance(ceid: int, request: Request = None):
    """R174y 舞种级开场推进：开放指定舞种评分，裁判页据此自动跳转（多舞种场次逐舞开放）。"""
    s = require_staff(request, None)
    if s["role"] not in ("host", "admin"):
        raise HTTPException(status_code=403, detail="仅主持人或管理员可开放舞种")
    ev, comp = _require_active_event(ceid)
    body = await request.json()
    dance = str(body.get("dance") or "").strip()
    if ev["status"] != "scoring":
        raise HTTPException(status_code=400, detail="场次未开赛——先开场再逐舞开放")
    ds = dances_of(ceid)
    if dance not in ds:
        raise HTTPException(status_code=400, detail="舞种不属于该场次")
    db.get_db().execute("UPDATE events SET current_dance=? WHERE id=?", (dance, ceid))
    db.get_db().commit()
    _audit(_actor_name(s), "dance_open", "event:{0}".format(ceid),
           "{0} 开放舞种评分：{1}".format(ev["code"], dance), _client_ip(request))
    sse.bus.publish(comp["id"], "dance_opened", {"event_id": ceid, "dance": dance})
    return {"ok": True, "dance": dance}


@app.post("/api/competition-events/{ceid}/close")
async def api_close(ceid: int, request: Request = None):
    require_admin(request)
    ev, comp = _require_active_event(ceid)
    if ev["status"] != "scoring":   # R85 状态机守卫：关闭评分仅限评分中（防误触把已发布/已计算场次打回待赛）
        raise HTTPException(status_code=400, detail="仅评分中的场次可关闭（已发布场次请先撤回）")
    db.get_db().execute("UPDATE events SET status='pending' WHERE id=?", (ceid,))
    db.get_db().commit()
    sse.bus.publish(comp["id"], "competition_event_closed", {"event_id": ceid})
    return {"ok": True}


@app.post("/api/events/{competition_id}/judges-toggle")
async def api_judges_toggle(competition_id: int, request: Request = None):
    """R112 裁判启用/禁用（赛事管理员，竞赛级）：{judge: "J3", enabled: false}。
    禁用裁判不能查看/提交任何场次评分；收齐判定按启用裁判。"""
    require_admin(request)
    comp = _comp_or_404(competition_id)
    ca = _compadmin(request)
    if ca and comp["id"] != ca["comp_id"]:
        raise HTTPException(status_code=403, detail="赛事管理员仅可操作自己的赛事")
    body = await request.json()
    judge = str(body.get("judge") or "").strip().upper()
    enabled = bool(body.get("enabled"))
    registered = {j["code"] for j in db.rows(db.get_db().execute(
        "SELECT code FROM judges WHERE competition_id=?", (competition_id,)))}
    if judge not in registered:
        raise HTTPException(status_code=400, detail="裁判不在本赛事名单中: " + judge)
    conn = db.get_db()
    disabled = _disabled_judges(competition_id)
    if enabled:
        disabled = [j for j in disabled if j != judge]
    elif judge not in disabled:
        disabled.append(judge)
    conn.execute("UPDATE competitions SET judges_disabled=? WHERE id=?", (",".join(disabled), competition_id))
    conn.commit()
    _audit(_actor_name(_session(request)), "judges_toggle", "competition:{0}".format(competition_id),
           judge + (" 启用" if enabled else " 禁用"), _client_ip(request))
    sse.bus.publish(competition_id, "checkin_changed", {"judges_toggle": judge})
    return {"ok": True, "judge": judge, "enabled": enabled, "disabled": disabled}


@app.get("/api/competition-events/{ceid}/progress")
async def api_progress(ceid: int, request: Request = None):
    require_admin(request)
    ev = _event_or_404(ceid)
    roster_list = roster(ceid)
    dances = dances_of(ceid)
    ev_full = _event_or_404(ceid)
    jcodes, assigned = _event_judges(ev_full, ev["competition_id"])
    conn = db.get_db()
    matrix = {}
    for j in jcodes:
        per_dance = {}
        for d in dances:
            got = conn.execute(
                "SELECT competitor_number FROM score_records WHERE event_id=? AND judge_code=? AND dance_name=?",
                (ceid, j, d)).fetchall()
            per_dance[d] = sorted({r["competitor_number"] for r in got} & set(roster_list))
        matrix[j] = per_dance
    complete = is_complete(ev, roster_list, dances, jcodes)
    return {"roster": roster_list, "dances": dances, "judges": jcodes, "matrix": matrix,
            "complete": complete, "status": ev["status"], "assigned": assigned,
            "registered": judges_of(ev["competition_id"]),
            "calc_note": ("" if complete else _auto_calc_notes.get(ceid, ""))}


# ----------------------------------------------- schedule editing (FR-C1/J2)
@app.post("/api/events/{competition_id}/schedule/add")
async def api_schedule_add(competition_id: int, request: Request = None):
    """单场新增（FR-J2 低复杂度动线）：任意轮次可挂新场次。"""
    require_admin(request)
    comp = _comp_or_404(competition_id)
    body = await request.json()
    code = str(body.get("code") or "").strip()
    proj = str(body.get("project") or "").strip()
    try:
        rnd = int(body.get("round") or 1)
    except (TypeError, ValueError):
        raise HTTPException(status_code=400, detail="轮次必须为整数")
    if not code or not proj:
        raise HTTPException(status_code=400, detail="场次编号与项目编号必填")
    typ = str(body.get("type") or "SKATING").strip().upper()
    typ_map = {"SKATING": "顺位法", "MARK": "Mark制", "SCORE": "评分制"}
    if typ not in typ_map:
        raise HTTPException(status_code=400, detail="评分类型须为 SKATING/MARK/SCORE")
    conn = db.get_db()
    if conn.execute("SELECT 1 FROM events WHERE competition_id=? AND code=?", (competition_id, code)).fetchone():
        raise HTTPException(status_code=400, detail="场次编号已存在")
    # 全部校验前置：roster 校验失败时不得留下任何已插入的行（R39 复审 P2：幽灵场次）
    roster = [x.strip() for x in str(body.get("roster") or "").replace("，", ",").split(",") if x.strip()]
    # 任意轮次均可预填上场名单（晋级轮回填场景同样需要）；开场(open)前可随时调整
    if roster:
        known = {c["number"] for c in db.rows(conn.execute(
            "SELECT number FROM competitors WHERE competition_id=?", (competition_id,)))}
        unknown = [n for n in roster if n not in known]
        if unknown:
            raise HTTPException(status_code=400,
                                detail="背号不在选手库中: " + ",".join(unknown[:5]))
    cur = conn.execute(
        "INSERT INTO events(competition_id, code, name, project_code, round, scoring_type, advancement_count, status) "
        "VALUES(?,?,?,?,?,?,?,'pending')",
        (competition_id, code, str(body.get("name") or code), proj, rnd, typ_map[typ],
         int(body.get("adv") or 0)))
    ev_id = cur.lastrowid
    dances = [x.strip() for x in str(body.get("dances") or "华尔兹").replace("，", ",").split(",") if x.strip()]
    for k, dname in enumerate(dances):
        conn.execute("INSERT INTO event_dances(event_id, name, ord) VALUES(?,?,?)", (ev_id, dname, k))
    for num in roster:
        conn.execute("INSERT OR IGNORE INTO event_competitors(event_id, competitor_number) VALUES(?,?)", (ev_id, num))
    conn.commit()
    sse.bus.publish(comp["id"], "schedule_changed", {"added": code})
    return {"ok": True, "event_id": ev_id, "code": code}


@app.put("/api/competition-events/{ceid}")
async def api_event_edit(ceid: int, request: Request = None):
    """编辑场次（仅 pending：未开场才可改结构，避免破坏评分一致性）。"""
    require_admin(request)
    ev = _event_or_404(ceid)
    if ev["status"] != "pending":
        raise HTTPException(status_code=400, detail="仅未开场的场次可编辑")
    conn = db.get_db()
    body = await request.json()
    fields, vals = [], []
    for key, col in (("name", "name"), ("type", "scoring_type"), ("adv", "advancement_count"), ("team_mode", "team_mode")):
        if key in body:
            v = body[key]
            if key == "type":
                typ_map = {"SKATING": "顺位法", "MARK": "Mark制", "SCORE": "评分制"}
                v = typ_map.get(str(v).strip().upper())
                if not v:
                    raise HTTPException(status_code=400, detail="评分类型须为 SKATING/MARK/SCORE")
            if key == "team_mode" and str(v).strip() not in ("standard", "freshman_half", "exclude"):
                raise HTTPException(status_code=400, detail="团体计分模式须为 standard/freshman_half/exclude")
            vals.append(v); fields.append(f"{col}=?")
    if fields:
        vals.append(ceid)
        conn.execute(f"UPDATE events SET {', '.join(fields)} WHERE id=?", vals)
    if "dances" in body:
        dances = [x.strip() for x in str(body["dances"]).replace("，", ",").split(",") if x.strip()]
        if dances:
            conn.execute("DELETE FROM event_dances WHERE event_id=?", (ceid,))
            for k, dname in enumerate(dances):
                conn.execute("INSERT INTO event_dances(event_id, name, ord) VALUES(?,?,?)", (ceid, dname, k))
    conn.commit()
    sse.bus.publish(ev["competition_id"], "schedule_changed", {"edited": ev["code"]})
    return {"ok": True}


@app.delete("/api/competition-events/{ceid}")
async def api_event_delete(ceid: int, request: Request = None):
    """删除场次（仅 pending）。"""
    s = require_admin(request)
    ev = _event_or_404(ceid)
    if ev["status"] != "pending":
        raise HTTPException(status_code=400, detail="仅未开场的场次可删除（先退回或关闭后清理）")
    comp_id = ev["competition_id"]
    conn = db.get_db()
    conn.execute("DELETE FROM event_dances WHERE event_id=?", (ceid,))
    conn.execute("DELETE FROM event_competitors WHERE event_id=?", (ceid,))
    conn.execute("DELETE FROM events WHERE id=?", (ceid,))
    conn.commit()
    _audit(_actor_name(s), "ce_delete", f"event:{ceid}",
           f"{ev['code']} {ev['name']}", _client_ip(request))
    sse.bus.publish(comp_id, "schedule_changed", {"deleted": ev["code"]})
    return {"ok": True}


@app.put("/api/events/{competition_id}")
async def api_event_settings(competition_id: int, request: Request = None):
    """赛事设置：名称/日期/地点（FR-A3）。"""
    require_admin(request)
    comp = _comp_or_404(competition_id)
    body = await request.json()
    fields, vals = [], []
    for key in ("name", "date", "location"):
        if key in body and str(body[key]).strip():
            fields.append(f"{key}=?"); vals.append(str(body[key]).strip())
    if fields:
        vals.append(competition_id)
        db.get_db().execute(f"UPDATE competitions SET {', '.join(fields)} WHERE id=?", vals)
        db.get_db().commit()
    return {"ok": True}


@app.post("/api/competition-events/{ceid}/return-scores")
async def api_return_scores(ceid: int, request: Request = None):
    """FR-G5 评分退回：清空本场评分与结果，状态回到评分中，裁判重新提交。"""
    s = require_admin(request)
    ev, comp = _require_active_event(ceid)
    if ev["status"] not in ("scoring", "calculated", "published"):
        raise HTTPException(status_code=400, detail="当前状态不可退回")
    conn = db.get_db()
    cleared = conn.execute("SELECT COUNT(*) c FROM score_records WHERE event_id=?", (ceid,)).fetchone()["c"]
    conn.execute("DELETE FROM score_records WHERE event_id=?", (ceid,))
    conn.execute("DELETE FROM results WHERE event_id=?", (ceid,))
    conn.execute("UPDATE events SET status='scoring', published=0 WHERE id=?", (ceid,))
    conn.commit()
    _audit(_actor_name(s), "return_scores", f"event:{ceid}",
           f"{ev['code']} {ev['name']}：清空评分 {cleared} 条，状态回到评分中", _client_ip(request))
    sse.bus.publish(comp["id"], "score_returned", {"event_id": ceid})
    return {"ok": True, "event_id": ceid}


@app.post("/api/competition-events/{ceid}/calculate")
async def api_calculate(ceid: int, request: Request = None):
    require_admin(request)
    ev, comp = _require_active_event(ceid)
    if not checked_roster(ceid):
        raise HTTPException(status_code=400, detail="本场尚无已检录选手，无法计算（请先完成检录）")
    try:
        data = calculate_event(ev)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    sse.bus.publish(comp["id"], "calculation_done", {"event_id": ceid})
    return {"ok": True, "results": data}


_auto_calc_notes = {}   # R85：自动计算失败的可见化（ceid -> 原因），progress API 暴露给控制台


# ---------------- R90 赛程生成引擎（项目管理 Tab）：统一/单项目配置 → 多轮 × 同轮分组 × 并组 ----------------
def _round_names(total):
    """轮次名：2=[预赛,决赛] 3=[预赛,复赛,决赛] 4=[预赛,复赛,半决赛,决赛] 更多=预赛,第1..N轮,决赛"""
    if total <= 1:
        return ["决赛"]
    head = ["预赛"]
    tail = ["决赛"]
    mid = total - 2
    if mid == 1:
        return head + ["复赛"] + tail
    if mid == 2:
        return head + ["复赛", "半决赛"] + tail
    return head + ["第{0}轮".format(i + 1) for i in range(mid)] + tail


def _heat_labels(n):
    return [chr(ord("A") + i) if i < 26 else chr(ord("A") + i % 26) + str(i // 26 + 1) for i in range(n)]


def _team_mode_for(conn, competition_id, project_code, display_name, explicit=None):
    """生成场次时确定 team_mode：显式指定（项目管理 UI）> 既有非 standard 沿用 > 项目名推导。"""
    if explicit in ("standard", "freshman_half", "exclude"):
        return explicit
    prev = conn.execute(
        "SELECT team_mode FROM events WHERE competition_id=? AND project_code=? AND team_mode IS NOT NULL AND team_mode!='' "
        "ORDER BY id DESC LIMIT 1", (competition_id, project_code)).fetchone()
    if prev and prev["team_mode"] != "standard":
        return prev["team_mode"]
    if "老带新" in (display_name or ""):
        return "freshman_half"
    return "standard"


def _derive_rounds(entries_n, cap, final_size, mode, rounds_spec):
    """收敛式轮次推导（R91）：从报项数逐轮收敛到决赛人数 F。
    自动：每场约取一半 ceil(e/场数/2)，直到 e ≤ F（该轮为决赛前最后一轮选拔，合计恰好 F）→ 决赛。
    手动：rounds_spec 为每场晋级数序列；校验 严格递减且末轮合计 == F，否则 400 带建议值。
    返回 [{heats, per_heat, entries}]（最后一项为决赛，entries ≤ cap）。"""
    rounds, e = [], entries_n
    if mode == "manual" and rounds_spec:
        for a in rounds_spec:
            h = max(1, -(-e // cap))
            e_next = h * a
            if e_next >= e:
                raise HTTPException(status_code=400,
                                    detail="晋级设置无法有效淘汰（{0} 人取 {1}），请调小晋级数或增加轮次".format(e, a))
            rounds.append({"heats": h, "per_heat": a, "entries": e})
            e = e_next
        if e != final_size:
            raise HTTPException(status_code=400,
                                detail="末轮剩余 {0} 对 ≠ 决赛人数 {1}，请调整晋级序列（自动模式下系统会自动收敛）".format(e, final_size))
        rounds.append({"heats": max(1, -(-final_size // cap)), "per_heat": 0, "entries": final_size})
        return rounds
    while e > final_size:
        h = max(1, -(-e // cap))
        per = max(1, -(-e // h // 2))          # 每场约取一半
        if h * per < final_size:
            per = max(1, -(-final_size // h))  # 保证合计 ≥ 决赛人数
        rounds.append({"heats": h, "per_heat": per, "entries": e})
        e = h * per
    rounds.append({"heats": max(1, -(-e // cap)), "per_heat": 0, "entries": e})
    return rounds


def _generate_project_schedule(conn, competition_id, project_code, cfg):
    """R91 生成单个项目的完整结构：项目人数上限拆项 → 逐轮收敛（每场 ≤ 每场上限）→ 决赛（恰好决赛人数）。
    cfg: {max_entries, cap, final_size, mode(auto|manual), rounds(list), strategy}。
    返回 (created, structure)。仅待赛场次可重建。"""
    cap = cfg["cap"]
    f_size = max(1, int(cfg["final_size"]))
    evs = db.rows(conn.execute(
        "SELECT id, status FROM events WHERE competition_id=? AND project_code=?",
        (competition_id, project_code)))
    if any(e["status"] != "pending" for e in evs):
        raise HTTPException(status_code=409,
                            detail="项目 {0} 存在已开场/已计算/已发布场次，不能重新生成".format(project_code))
    names = _project_display_names(conn, competition_id)
    display = _clean_round_words(names.get(project_code) or project_code)
    team_mode = _team_mode_for(conn, competition_id, project_code, display, explicit=cfg.get("team_mode"))
    for e in evs:
        conn.execute("DELETE FROM event_competitors WHERE event_id=?", (e["id"],))
        conn.execute("DELETE FROM event_dances WHERE event_id=?", (e["id"],))
    conn.execute("DELETE FROM events WHERE competition_id=? AND project_code=?", (competition_id, project_code))
    members = [(r["number"], (r["unit"] or "").strip()) for r in db.rows(conn.execute(
        "SELECT number, unit FROM competitors WHERE competition_id=? AND project_code=? ORDER BY number",
        (competition_id, project_code)))]
    structure, created = [], 0

    # ---- 第 1 步：项目人数上限拆项（同单位排开/随机，组标 A/B/C…，名称体现）----
    if len(members) > cfg["max_entries"]:
        n_groups = -(-len(members) // cfg["max_entries"])
        labels = _heat_labels(n_groups)
        groups = _assign_groups(members, n_groups, cfg["strategy"], project_code)
        child_defs = []
        for gi, label in enumerate(labels):
            child_code = project_code + label
            while conn.execute("SELECT 1 FROM projects WHERE competition_id=? AND code=?",
                               (competition_id, child_code)).fetchone():
                label = label + "X"
                child_code = project_code + label
            child_name = "{0} {1}组".format(display, label)
            conn.execute("INSERT INTO projects(competition_id, code, name) VALUES(?,?,?) "
                         "ON CONFLICT(competition_id, code) DO UPDATE SET name=excluded.name",
                         (competition_id, child_code, child_name))
            child_defs.append({"code": child_code, "name": child_name,
                               "members": [num for num, _ in groups[gi]]})
        # 拆项后选手归属子项目（competitors.project_code 改写为子编号）
        # R91 修复：WHERE 必须带原项目编号——同背号常跨项目报项，缺条件会错误改写其他项目的行
        assigned = {}
        for cd in child_defs:
            for num in cd["members"]:
                assigned[num] = cd["code"]
        for num, cc in assigned.items():
            conn.execute("UPDATE competitors SET project_code=? WHERE competition_id=? AND number=? AND project_code=?",
                         (cc, competition_id, num, project_code))
    else:
        child_defs = [{"code": project_code, "name": display,
                       "members": [num for num, _ in members]}]

    # ---- 第 2 步：逐轮收敛生成场次 ----
    for cd in child_defs:
        e_list = cd["members"]
        rounds = _derive_rounds(len(e_list), cfg["cap"], f_size, cfg.get("mode") or "auto", cfg.get("rounds") or [])
        r_names = _round_names(len(rounds))
        prev_left = e_list
        for ri, rd in enumerate(rounds):
            is_final = ri == len(rounds) - 1
            styp = "顺位法" if is_final else "Mark制"
            adv = 0 if is_final else rd["per_heat"]
            n_heats = rd["heats"]
            labels = _heat_labels(n_heats) if n_heats > 1 else [""]
            # 本轮上场：首轮 = 组内全名单；后续轮 = 晋级确认回填（生成时名单留空）
            entr_r = prev_left if ri == 0 else []
            groups_r = _assign_groups([(x, "") for x in entr_r], n_heats, cfg["strategy"],
                                      "{0}-{1}".format(project_code, ri))
            word = r_names[ri]
            suffix = "R{0}".format(ri + 1)
            for hi, label in enumerate(labels):
                g = groups_r[hi]
                code = "{0}-{1}{2}".format(cd["code"], suffix, label)
                name = "{0} {1}{2}".format(cd["name"], word, " {0}组".format(label) if label else "")
                cur = conn.execute(
                    "INSERT INTO events(competition_id, code, name, project_code, round, scoring_type, advancement_count, team_mode) "
                    "VALUES(?,?,?,?,?,?,?,?)",
                    (competition_id, code, name, cd["code"], ri + 1, styp, adv, team_mode))
                # R174j 场次舞种以项目 dances 为准（推断仅兜底）——此前按名称推断，
                # C组/A组/B组 被推断成标准舞系舞种，大类徽标与场次舞种随之错误
                pd_row = conn.execute(
                    "SELECT dances FROM projects WHERE competition_id=? AND code=?",
                    (competition_id, cd["code"])).fetchone()
                pd = [x.strip() for x in ((pd_row[0] if pd_row else "") or "").split(",") if x.strip()]
                for k, dname in enumerate(pd or _infer_dances(cd["name"])):
                    conn.execute("INSERT INTO event_dances(event_id, name, ord) VALUES(?,?,?)", (cur.lastrowid, dname, k))
                g_nums = [num for num, _ in g]
                for num in g_nums:
                    conn.execute("INSERT OR IGNORE INTO event_competitors(event_id, competitor_number) VALUES(?,?)",
                                 (cur.lastrowid, num))
                created += 1
                structure.append({"round": ri + 1, "code": code, "name": name, "size": len(g_nums),
                                  "advance": 0 if is_final else adv})
            # 下一轮入场 = 各场各取前 adv 合计
            if not is_final:
                prev_left = []
                for g in groups_r:
                    prev_left.extend([num for num, _ in g[:adv] if num])
                prev_left = sorted(set(prev_left), key=lambda x: (len(x), x))
    return created, structure


@app.post("/api/events/{competition_id}/gen-preview")
async def api_gen_preview(competition_id: int, request: Request = None):
    """R91 生成预览（项目管理 Tab）：统一或单项目配置 → 各项目拆项/轮次/场次结构摘要（不写库）。"""
    require_admin(request)
    try:
        body = await request.json()
    except Exception:
        body = {}
    _comp_or_404(competition_id)
    cfg = _gen_cfg_from_body(body)
    conn = db.get_db()
    overrides = {r["project_code"]: dict(r) for r in db.rows(conn.execute(
        "SELECT * FROM schedule_gen_config WHERE competition_id=? AND project_code!=''",
        (competition_id,)))}
    out = []
    # R105b：项目清单/名称/团体计分回显一律来自**实际场次**（与场次总表导入保持一致），
    # 报项表（competitors）只决定该项目能否按参数重新生成名单（can_generate）。
    ev_projs = db.rows(conn.execute(
        "SELECT project_code, MIN(run_seq) seq FROM events WHERE competition_id=? "
        "GROUP BY project_code ORDER BY MIN(run_seq)", (competition_id,)))
    disp = _project_display_names(conn, competition_id)
    comp_counts = {r["project_code"]: r["c"] for r in db.rows(conn.execute(
        "SELECT project_code, COUNT(DISTINCT number) c FROM competitors WHERE competition_id=? GROUP BY project_code",
        (competition_id,)))}
    for p in ev_projs:
        code = p["project_code"]
        ov = overrides.get(code) or {}
        # 实际上场人数（该项目全部场次去重背番号）
        roster = conn.execute(
            "SELECT COUNT(DISTINCT competitor_number) c FROM event_competitors ec "
            "JOIN events e ON e.id=ec.event_id WHERE e.competition_id=? AND e.project_code=?",
            (competition_id, code)).fetchone()["c"]
        # events 上的实际团体计分（同项目应一致；多值时取非 standard 优先）
        modes = [r["team_mode"] or "standard" for r in db.rows(conn.execute(
            "SELECT DISTINCT team_mode FROM events WHERE competition_id=? AND project_code=?",
            (competition_id, code)))]
        ev_mode = modes[0] if len(modes) == 1 else ("exclude" if "exclude" in modes else ("freshman_half" if "freshman_half" in modes else "standard"))
        c = dict(cfg, **{k: ov[k] for k in ("max_entries", "cap", "final_size", "mode", "rounds_spec", "strategy", "team_mode") if ov.get(k)})
        if not c.get("team_mode"):
            c["team_mode"] = ev_mode   # 覆盖表回显实际值
        # 报项表人数 ≥ 实际上场名单才允许按参数重建（生成引擎按 competitors 取名单）
        can_gen = comp_counts.get(code, 0) >= roster and roster > 0
        entries_disp = roster
        rounds = _derive_rounds(entries_disp, c["cap"], c["final_size"], c["mode"], _parse_rounds_spec(c["rounds_spec"]))
        rounds_txt = " → ".join("{0} 场×{1}取{2}".format(r["heats"], r["entries"], r["per_heat"] or "决赛") for r in rounds)
        out.append({"project": code, "name": disp.get(code, code), "entries": entries_disp,
                    "roster": roster, "can_generate": can_gen,
                    "max_entries": c["max_entries"], "cap": c["cap"], "final_size": c["final_size"],
                    "mode": c["mode"], "rounds_spec": c["rounds_spec"], "strategy": c["strategy"],
                    "team_mode": c.get("team_mode") or "",
                    "n_groups": rounds[0]["heats"] if rounds else 0,
                    "round_names": _round_names(len(rounds)),
                    "structure": [{"round": r["entries"], "heats": r["heats"], "per_heat": r["per_heat"]} for r in rounds],
                    "events": sum(1 for _ in rounds)})
    return {"projects": out}


def _gen_cfg_from_body(body):
    return {"max_entries": max(2, int(body.get("max_entries") or 24)),
            "cap": max(2, int(body.get("cap") or 12)),
            "final_size": max(1, int(body.get("final_size") or 8)),
            "mode": "manual" if body.get("mode") == "manual" else "auto",
            "rounds_spec": str(body.get("rounds_spec") or "").strip(),
            "strategy": body.get("strategy") or "unit_spread",
            "team_mode": str(body.get("team_mode") or "").strip() or None}


def _parse_rounds_spec(spec):
    return [int(x) for x in re.split(r"[,，]", str(spec or "")) if x.strip().isdigit()]


@app.post("/api/events/{competition_id}/generate-schedule")
async def api_generate_schedule(competition_id: int, request: Request = None):
    """R90 按配置生成赛程（项目管理 Tab 应用按钮）：project_code 给定=单项目；缺省=全部项目。
    全量重生成各项目场次（多轮 × 同轮分组 × 并组），仅 pending 项目参与（任一非 pending → 409 整体拒绝）。
    配置持久化（schedule_gen_config），下次导入新选手后重按此配置生成。"""
    s = require_admin(request)
    _comp_or_404(competition_id)
    try:
        body = await request.json()
    except Exception:
        body = {}
    cfg = _gen_cfg_from_body(body)
    only = body.get("project_code") or None
    conn = db.get_db()
    # 全量模式：先整体检查所有项目全部 pending
    targets = []
    if only:
        # R105b：单项目生成要求报项表有该项目（名单来源）——场次总表导入的项目不能按参数重建
        has_comp = conn.execute(
            "SELECT COUNT(*) c FROM competitors WHERE competition_id=? AND project_code=?",
            (competition_id, only)).fetchone()["c"]
        if not has_comp:
            raise HTTPException(status_code=400,
                                detail="项目 {0} 的上场名单来自场次总表导入（报项表无该项目的选手），不能按参数重新生成；如需调整请重新执行场次总表导入".format(only))
        targets.append(only)
    else:
        for p in db.rows(conn.execute(
                "SELECT DISTINCT project_code FROM competitors WHERE competition_id=?", (competition_id,))):
            targets.append(p["project_code"])
    blocked = db.rows(conn.execute(
        "SELECT code, status FROM events WHERE competition_id=? AND status!='pending'"
        + (" AND project_code=?" if only else ""), (competition_id,) + ((only,) if only else ())))
    if blocked:
        raise HTTPException(status_code=409, detail="存在非待赛场次（{0}…）——请先撤回/退回/清理后再生成".format(
            "、".join(e["code"] for e in blocked[:5])))
    overrides = {r["project_code"]: dict(r) for r in db.rows(conn.execute(
        "SELECT * FROM schedule_gen_config WHERE competition_id=? AND project_code!=''",
        (competition_id,)))}
    conn.execute("DELETE FROM schedule_gen_config WHERE competition_id=?", (competition_id,))
    created_total = 0
    for code in sorted(targets):
        ov = overrides.get(code) or {}
        c = dict(cfg, **{k: ov[k] for k in ("max_entries", "cap", "final_size", "mode", "rounds_spec", "strategy", "team_mode") if ov.get(k)})
        created, structure = _generate_project_schedule(conn, competition_id, code, c)
        created_total += created
        conn.execute("INSERT INTO schedule_gen_config(competition_id, project_code, max_entries, cap, final_size, mode, rounds_spec, strategy, team_mode, updated_at) "
                     "VALUES(?,?,?,?,?,?,?,?,?,datetime('now','localtime')) "
                     "ON CONFLICT(competition_id, project_code) DO UPDATE SET max_entries=excluded.max_entries, cap=excluded.cap, "
                     "final_size=excluded.final_size, mode=excluded.mode, rounds_spec=excluded.rounds_spec, strategy=excluded.strategy, "
                     "team_mode=excluded.team_mode, updated_at=excluded.updated_at",
                     (competition_id, code, c["max_entries"], c["cap"], c["final_size"], c["mode"], c["rounds_spec"], c["strategy"], c.get("team_mode") or ""))
    conn.commit()
    _audit(_actor_name(s), "generate_schedule", "comp:{0}".format(competition_id),
           "按配置生成赛程：{0} 个项目 / {1} 场（项目上限 {2}，每场上限 {3}，决赛 {4}，晋级 {5}）".format(
               len(targets), created_total, cfg["max_entries"], cfg["cap"], cfg["final_size"],
               cfg["rounds_spec"] or "自动"), _client_ip(request))
    sse.bus.publish(competition_id, "schedule_changed", {"generated": created_total})
    return {"ok": True, "projects": len(targets), "events": created_total}


@app.get("/api/events/{competition_id}/gen-config")
async def api_gen_config(competition_id: int, request: Request = None):
    require_admin(request)
    rows = db.rows(db.get_db().execute(
        "SELECT project_code, cap, advances, strategy FROM schedule_gen_config WHERE competition_id=?",
        (competition_id,)))
    glob = next((r for r in rows if r["project_code"] == ""), None)
    return {"global": {"cap": glob["cap"] if glob else 12, "advances": glob["advances"] if glob else "",
                       "strategy": glob["strategy"] if glob else "unit_spread"},
            "overrides": [{"project": r["project_code"], "cap": r["cap"], "advances": r["advances"],
                           "strategy": r["strategy"]} for r in rows if r["project_code"] != ""]}


# ---------------- R89 项目拆分/分组（赛事管理员对具体项目的可操作项） ----------------
def _assign_groups(members, n_groups, strategy, seed):
    """成员 [(背番号, 单位)] → n_groups 分组。
    random：洗牌后轮转发牌；unit_spread：同单位尽量排开（单位频次降序逐个放入该单位最少的组）。"""
    rng = random.Random(seed)
    groups = [[] for _ in range(n_groups)]
    if strategy == "unit_spread":
        unit_count = {}
        for _, unit in members:
            if unit:
                unit_count[unit] = unit_count.get(unit, 0) + 1
        members = sorted(members, key=lambda m: (-unit_count.get(m[1], 0), m[0]))
        for num, unit in members:
            best, best_key = None, None
            for gi, g in enumerate(groups):
                same = sum(1 for _, u in g if u == unit)
                key = (same, len(g))
                if best_key is None or key < best_key:
                    best, best_key = gi, key
            groups[best].append((num, unit))
    else:
        members = members[:]
        rng.shuffle(members)
        for i, m in enumerate(members):
            groups[i % n_groups].append(m)
    return groups


@app.get("/api/events/{competition_id}/split-routing")
async def api_split_routing(competition_id: int, request: Request = None):
    """R89 拆分路由表：父编号 → 子分组配置与当前人数。"""
    require_admin(request)
    out = []
    for r in db.rows(db.get_db().execute(
            "SELECT parent_code, child_code, label, cap, strategy, rounds FROM project_splits WHERE competition_id=?",
            (competition_id,))):
        cnt = db.get_db().execute("SELECT COUNT(*) c FROM competitors WHERE competition_id=? AND project_code=?",
                                  (competition_id, r["child_code"])).fetchone()["c"]
        out.append({"parent": r["parent_code"], "child": r["child_code"], "label": r["label"],
                    "cap": r["cap"], "strategy": r["strategy"], "rounds": r["rounds"], "count": cnt})
    return {"routing": out}


@app.post("/api/events/{competition_id}/reset-scoring")
async def api_reset_scoring(competition_id: int, request: Request = None):
    """R86 恢复初始状态（赛事管理员能力）：清除本赛事全部评分/成绩/晋级回填/检录，
    所有场次回到待赛；保留报名名单、赛程定义（名称/舞种/制式/晋级名额/团体计分）、出场顺序、
    裁判与工作人员、直达链接与口令。用于测试后清理或比赛重赛。破坏性操作——记审计。"""
    s = require_admin(request)
    comp = db.rowdict(db.get_db().execute(
        "SELECT id, name FROM competitions WHERE id=?", (competition_id,)).fetchone())
    if not comp:
        raise HTTPException(status_code=404, detail="赛事不存在")
    # R133 破坏性操作加固：须请求体 confirm=赛事名全字匹配（comp21 比赛日被全量 reset 三次）
    try:
        body = await request.json()
    except Exception:
        body = {}
    if (body.get("confirm") or "").strip() != (comp["name"] or "").strip():
        raise HTTPException(status_code=400,
                            detail='破坏性操作：请在请求体传 confirm="{0}"（赛事名全字匹配）以确认恢复初始状态'.format(comp["name"]))
    conn = db.get_db()
    evs = db.rows(conn.execute("SELECT id, round FROM events WHERE competition_id=?", (competition_id,)))
    ids = [e["id"] for e in evs]
    multi_round_ids = [e["id"] for e in evs if e["round"] >= 2]
    for eid in ids:
        conn.execute("DELETE FROM score_records WHERE event_id=?", (eid,))
        conn.execute("DELETE FROM results WHERE event_id=?", (eid,))
        conn.execute("UPDATE event_competitors SET checked_in=0, checked_by=NULL, checked_at=NULL WHERE event_id=?", (eid,))
    for eid in multi_round_ids:   # 第 2 轮及以后的名单来自晋级回填——初始态应为空
        conn.execute("DELETE FROM event_competitors WHERE event_id=?", (eid,))
    conn.execute("UPDATE events SET status='pending', published=0, announced=0 WHERE competition_id=?",
                 (competition_id,))
    for eid in ids:
        _auto_calc_notes.pop(eid, None)
    conn.commit()
    _audit(_actor_name(s), "reset_scoring", "comp:{0}".format(competition_id),
           "恢复初始状态：清除 {0} 场的评分/成绩/晋级回填/检录".format(len(ids)), _client_ip(request))
    sse.bus.publish(competition_id, "schedule_changed", {"reset": True})
    return {"ok": True, "events_reset": len(ids)}


def _disabled_judges(competition_id):
    """R112 竞赛级禁用裁判名单（逗号分隔，空=全部启用）。"""
    row = db.get_db().execute(
        "SELECT judges_disabled FROM competitions WHERE id=?", (competition_id,)).fetchone()
    if row is None:
        return []
    raw = row["judges_disabled"] if "judges_disabled" in row.keys() else ""
    return [j.strip() for j in (raw or "").split(",") if j.strip()]


def _event_judges(ev, competition_id):
    """R112 本场有效裁判 = 全部登记裁判 - 竞赛级禁用名单（默认全部启用）。
    返回 (有效裁判列表, 是否有禁用)。"""
    registered = judges_of(competition_id)
    disabled = _disabled_judges(competition_id)
    if disabled:
        return [j for j in registered if j not in disabled], True
    return registered, False


def _judge_assigned_guard(ev, judge_code):
    """R112 启用门禁：裁判被竞赛级禁用 → 拒绝提交/查看。"""
    disabled = _disabled_judges(ev["competition_id"])
    if str(judge_code) in disabled:
        raise HTTPException(status_code=403,
                            detail="您（" + str(judge_code) + "）已被管理员禁用评分，请联系赛事管理员")


def _auto_calculate_if_ready(ev, comp):
    if comp.get("is_trial"):
        return False   # R122c 试用赛：不自动算分（裁判反复练习，评分页刷新即重置）
    if ev["status"] != "scoring":
        return False
    ev = _event_or_404(ev["id"])
    eff, _used = _event_judges(ev, comp["id"])
    if not is_complete(ev, roster(ev["id"]), dances_of(ev["id"]), eff):
        return False
    try:
        calculate_event(ev)
    except ValueError as e:
        _auto_calc_notes[ev["id"]] = str(e)   # R85：不再静默——「已收齐但不计算」必须让管理员看见
        return False
    _auto_calc_notes.pop(ev["id"], None)
    sse.bus.publish(comp["id"], "calculation_done", {"event_id": ev["id"], "auto": True})
    return True


@app.get("/api/competition-events/{ceid}/results")
async def api_results(ceid: int, request: Request = None, type: str = "overall"):
    s = _session(request)
    if not s or s["role"] != "admin":
        raise HTTPException(status_code=401, detail="结果查询仅限管理端")
    _event_or_404(ceid)
    data = load_results(ceid)
    if not data:
        raise HTTPException(status_code=404, detail="尚未计算")
    if type == "detail":
        return {"type": "detail", "data": data}
    return {"type": type, "data": data}


@app.post("/api/competition-events/{ceid}/publish")
async def api_publish(ceid: int, request: Request = None):
    require_admin(request)
    ev, comp = _require_active_event(ceid)
    if ev["status"] != "calculated":
        raise HTTPException(status_code=400, detail="请先完成计算")
    conn = db.get_db()
    conn.execute("UPDATE events SET published=1, status='published' WHERE id=?", (ceid,))
    conn.commit()
    sse.bus.publish(comp["id"], "results_published", {"event_id": ceid})
    return {"ok": True}


@app.post("/api/competition-events/{ceid}/unpublish")
async def api_unpublish(ceid: int, request: Request = None):
    require_admin(request)
    ev, comp = _require_active_event(ceid)
    if ev["status"] != "published":   # R85 状态机守卫：撤回仅限已发布（防 scoring 态伪造成绩）
        raise HTTPException(status_code=400, detail="仅已发布的场次可撤回")
    db.get_db().execute("UPDATE events SET published=0, status='calculated' WHERE id=?", (ceid,))
    db.get_db().commit()
    sse.bus.publish(comp["id"], "results_unpublished", {"event_id": ceid})
    return {"ok": True}


# ------------------------------------------------------------------ judge API
@app.get("/api/judge/me/assignments")
async def api_assignments(request: Request = None):
    s = require_judge(request)
    comp = _current_competition(request)
    out = []
    if comp:
        for ev in db.rows(db.get_db().execute(
                "SELECT * FROM events WHERE competition_id=? AND status='scoring' ORDER BY code", (comp["id"],))):
            out.append({"event": ev, "dances": dances_of(ev["id"]),
                        "sheet_status": _judge_sheet_status(ev["id"], s["judge_code"])})
    return {"competition": comp, "assignments": out}


@app.get("/api/judge/competition-events/{ceid}/dances/{dance}/sheet")
async def api_sheet(ceid: int, dance: str, request: Request = None):
    s = require_judge(request)
    ev = _event_or_404(ceid)
    _judge_assigned_guard(ev, s["judge_code"])
    if ev["status"] != "scoring":
        raise HTTPException(status_code=400, detail="场次未在评分中")
    roster_list = roster(ceid)
    skating = scoring_type_of(ev) == ScoringType.SKATING
    marks = {}
    for num in roster_list:
        row = db.rowdict(db.get_db().execute(
            "SELECT placement, mark FROM score_records WHERE event_id=? AND judge_code=? AND dance_name=? AND competitor_number=?",
            (ceid, s["judge_code"], dance, num)).fetchone())
        marks[num] = (row or {}).get("placement" if skating else "mark")
    return {"dance": dance, "roster": roster_list, "skating": skating, "values": marks}



def _sheet_mark_value(kind, v):
    if kind == "mark":
        return 1 if v else 0
    if kind == "score":
        return float(v)
    return None


def _sheet_placement_value(kind, v):
    return int(v) if kind == "skating" else None


@app.put("/api/judge/competition-events/{ceid}/dances/{dance}/sheet")
async def api_submit_sheet(ceid: int, dance: str, request: Request = None):
    s = require_judge(request)
    ev, comp = _require_active_event(ceid)
    _judge_assigned_guard(ev, s["judge_code"])
    if ev["status"] != "scoring":
        raise HTTPException(status_code=400, detail="场次已关闭评分")
    if dance not in dances_of(ceid):   # R82：舞种必须属于本场次——防自动化/误操作污染评分记录
        raise HTTPException(status_code=400, detail="舞种不属于该场次")
    # R174y 舞种级开场：裁判只能提交当前开放舞种（流程由主持人控制）
    cur_dance = ev["current_dance"] if "current_dance" in ev.keys() else ""
    if cur_dance and dance != cur_dance:
        raise HTTPException(status_code=400, detail="该舞种未开放评分（当前舞种：{0}）".format(cur_dance))
    # R174y 提交后锁定：同裁判同舞种已有记录即拒绝重交（冒烟反馈：提交后不应再可更改）
    already = db.get_db().execute(
        "SELECT 1 FROM score_records WHERE event_id=? AND judge_code=? AND dance_name=? LIMIT 1",
        (ceid, s["judge_code"], dance)).fetchone()
    if already:
        raise HTTPException(status_code=400, detail="本舞种已提交并锁定，不能重复提交")
    body = await request.json()
    roster_list = set(roster(ceid))
    checked = set(checked_roster(ceid))
    values = body.get("values") or {}
    kind = scoring_kind(ev)
    skating = kind == "skating"

    # 服务端复验（不信任客户端）
    if kind == "score":
        if set(values.keys()) != checked:
            raise HTTPException(status_code=400, detail="必须为全部已检录队伍提交评分")
        for v in values.values():
            try:
                fv = float(v)
            except (TypeError, ValueError):
                raise HTTPException(status_code=400, detail="评分必须为 0~10 的数值")
            if isinstance(v, bool):
                raise HTTPException(status_code=400, detail="评分必须为数值（布尔标记不属于评分制）")
            if not (0 <= fv <= 10) or round(fv, 1) != fv:
                raise HTTPException(status_code=400, detail="评分须为 0~10 且最多一位小数")
    elif skating:
        # R120 缺评容忍：允许部分名次提交（未评选手按缺评计——不计该裁判票）
        if not values:
            raise HTTPException(status_code=400, detail="至少需提交一名选手的名次")
        unknown = set(values.keys()) - checked
        if unknown:
            raise HTTPException(status_code=400, detail="背号不在已检录名单中: " + ",".join(sorted(unknown)[:5]))
        placements = []
        for num, v in values.items():
            try:
                p = int(v)
            except (TypeError, ValueError):
                raise HTTPException(status_code=400, detail="名次必须为 1~N 的整数")
            if not (1 <= p <= len(checked)):
                raise HTTPException(status_code=400, detail="名次超出范围 1~N")
            placements.append(p)
        if len(set(placements)) != len(placements):
            raise HTTPException(status_code=400, detail="同一裁判的名次不得重复")
    elif kind == "mark":
        # Mark制（滑冰制预赛）：裁判**只对选中的选手**给 mark（core 语义：mark is True 计票，
        # 未选中选手无记录、票数 0）。提交即整体替换该裁判该舞种的全部标记。
        # 检录门禁：只能给已检录选手 mark。
        if not set(values.keys()) <= checked:
            raise HTTPException(status_code=400, detail="标记对象必须为已检录选手")
        for v in values.values():
            if not isinstance(v, bool):
                raise HTTPException(status_code=400, detail="Mark制为布尔标记（true/false）")
        if not any(values.values()):
            raise HTTPException(status_code=400, detail="至少需勾选一名给予 Mark 的选手")

    conn = db.get_db()
    # R48 评分变更日志：捕获旧值 → 写入后记入 score_change_log（追加式历史）
    old_records = {}
    if kind != "mark":
        for r in conn.execute(
                "SELECT competitor_number, mark, placement FROM score_records "
                "WHERE event_id=? AND judge_code=? AND dance_name=?",
                (ceid, s["judge_code"], dance)).fetchall():
            old_records[r["competitor_number"]] = (r["mark"], r["placement"])
    if kind == "mark":
        # 整体替换：清除该裁判该舞种旧记录，仅保留本次勾选（给予 mark）的选手
        conn.execute("DELETE FROM score_records WHERE event_id=? AND judge_code=? AND dance_name=?",
                     (ceid, s["judge_code"], dance))
        for num, v in values.items():
            if v:
                conn.execute(
                    "INSERT INTO score_records(event_id, judge_code, competitor_number, dance_name, mark, placement) "
                    "VALUES(?,?,?,?,?,?)",
                    (ceid, s["judge_code"], str(num), dance, 1, None))
    else:
        for num, v in values.items():
            conn.execute(
                "INSERT INTO score_records(event_id, judge_code, competitor_number, dance_name, mark, placement) "
                "VALUES(?,?,?,?,?,?) ON CONFLICT(event_id, dance_name, judge_code, competitor_number) "
                "DO UPDATE SET mark=excluded.mark, placement=excluded.placement, timestamp=datetime('now','localtime')",
                (ceid, s["judge_code"], str(num), dance,
                 _sheet_mark_value(kind, v),
                 _sheet_placement_value(kind, v)))
    conn.commit()
    # R48 评分变更日志（追加式）
    for num in values:
        old_m, old_p = old_records.get(str(num), (None, None))
        new_m = _sheet_mark_value(kind, values[num]) if kind == "mark" else None
        new_p = _sheet_placement_value(kind, values[num]) if kind != "mark" else None
        if kind == "mark":
            new_m = 1 if values[num] else None
            new_p = None
        if (old_m, old_p) != (new_m, new_p):
            conn.execute(
                "INSERT INTO score_change_log(event_id, judge_code, competitor_number, dance_name,"
                " old_mark, new_mark, old_placement, new_placement, changed_by)"
                " VALUES(?,?,?,?,?,?,?,?,?)",
                (ceid, s["judge_code"], str(num), dance, old_m, new_m, old_p, new_p,
                 s.get("display_name") or s.get("judge_code") or s["role"]))
    conn.commit()
    sse.bus.publish(comp["id"], "score_submitted",
                    {"event_id": ceid, "dance": dance, "judge": s["judge_code"]})
    auto = _auto_calculate_if_ready(_event_or_404(ceid), comp)
    auto_pub = False
    if auto and comp.get("auto_publish"):
        # R57 自动发布开关：收齐自动算分后直接发布进大屏（按赛事配置，默认关）
        db.get_db().execute("UPDATE events SET published=1, status='published' WHERE id=?", (ceid,))
        db.get_db().commit()
        sse.bus.publish(comp["id"], "results_published", {"event_id": ceid})
        auto_pub = True
    return {"ok": True, "auto_calculated": auto, "auto_published": auto_pub}


# ---------------------------------------------- R48 数据持久化与容灾
# 设计原则：
#   1. JSON 导出 = 可读、可跨版本、可编辑后导入
#   2. SQLite 二进制备份 = 秒级、原子、可直接替换恢复
#   3. score_change_log = 追加式历史（每个分值变化一行，可回溯任意时点）
#   4. 导入 = 单事务原子写入，失败自动回滚
_BACKUP_TABLES = [
    "competitors", "judges", "events", "event_dances", "event_competitors",
    "score_records", "results", "audit_log", "score_change_log", "file_tiers",
]

_EXPORT_SCHEMA_VERSION = 1


@app.get("/api/export/json")
async def export_json(request: Request = None):
    """全量 JSON 结构化导出（admin）。"""
    require_admin(request)
    conn = db.get_db()
    tables = {}
    for tbl in _BACKUP_TABLES:
        rows = db.rows(conn.execute(f"SELECT * FROM {tbl}").fetchall())
        tables[tbl] = rows
    comp = _active_competition()
    payload = {
        "format": "dancesport-backup",
        "version": _EXPORT_SCHEMA_VERSION,
        "created_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
        "competition": dict(comp) if comp else None,
        "tables": tables,
    }
    text = json.dumps(payload, ensure_ascii=False, indent=None, separators=(",", ":"))
    return Response(content=text.encode(), media_type="application/gzip",
                    headers={"Content-Disposition": 'attachment; filename="dancesport-export.json.gz"',
                             "Content-Encoding": "gzip"})


@app.post("/api/import/json")
async def import_json(request: Request = None):
    """从 JSON 结构化备份原子导入（admin）。单事务，失败全回滚。"""
    require_admin(request)
    body = await request.body()
    try:
        import gzip as _gz
        raw = _gz.decompress(body) if body[:2] == b"\x1f\x8b" else body
        payload = json.loads(raw)
    except Exception:
        raise HTTPException(status_code=400, detail="无法解析备份文件")
    if payload.get("format") != "dancesport-backup" or payload.get("version") != _EXPORT_SCHEMA_VERSION:
        raise HTTPException(status_code=400, detail="备份格式或版本不匹配")
    tables = payload.get("tables", {})
    conn = db.get_db()
    conn.execute("PRAGMA foreign_keys=OFF")
    try:
        conn.execute("BEGIN TRANSACTION")
        for tbl in reversed(_BACKUP_TABLES):
            conn.execute(f"DELETE FROM {tbl}")
        # 按依赖顺序正向插入
        for tbl in _BACKUP_TABLES:
            rows = tables.get(tbl, [])
            if not rows:
                continue
            cols = list(rows[0].keys())
            ph = ",".join("?" for _ in cols)
            conn.executemany(
                f"INSERT INTO {tbl} ({','.join(cols)}) VALUES ({ph})",
                [[r.get(c) for c in cols] for r in rows])
        conn.execute("COMMIT")
    except Exception as e:
        conn.execute("ROLLBACK")
        raise HTTPException(status_code=500, detail=f"导入失败已回滚: {e}")
    finally:
        conn.execute("PRAGMA foreign_keys=ON")
    return {"ok": True, "tables": {t: len(tables.get(t, [])) for t in tables}}


@app.get("/api/export/db")
async def export_sqlite(request: Request = None):
    """SQLite 二进制原份导出（admin）。秒级完成，可直接替换恢复。"""
    require_admin(request)
    conn = db.get_db()
    dst = "/tmp/dancesport-export.db"
    if os.path.exists(dst):
        os.remove(dst)
    dst_conn = sqlite3.connect(dst)
    conn.backup(dst_conn)
    dst_conn.close()
    return FileResponse(dst, media_type="application/x-sqlite3",
                        filename=f"dancesport-{time.strftime('%Y%m%d-%H%M%S')}.db")


@app.post("/api/import/db")
async def import_sqlite(request: Request = None):
    """从 SQLite 二进制文件替换整个数据库（admin）。原子替换，失败保留原库。"""
    require_admin(request)
    body = await request.body()
    if len(body) < 100:
        raise HTTPException(status_code=400, detail="文件过小")
    dst_path = DEFAULT_DB
    tmp_path = dst_path + ".import-tmp"
    with open(tmp_path, "wb") as f:
        f.write(body)
    # 验证完整性
    test_conn = sqlite3.connect(tmp_path)
    qc = test_conn.execute("PRAGMA integrity_check").fetchone()[0]
    test_conn.close()
    if qc != "ok":
        os.remove(tmp_path)
        raise HTTPException(status_code=400, detail="导入文件完整性校验失败")
    # 关闭现有连接 → 替换文件 → 重启
    # 注意：这会终止所有活动会话，调用方需确认
    os.replace(tmp_path, dst_path)
    for suffix in ("-wal", "-shm"):
        p = dst_path + suffix
        if os.path.exists(p):
            os.remove(p)
    raise HTTPException(status_code=503, detail="数据库已替换，服务即将重启以加载新数据。请稍后刷新页面。")


# ---------------------------------------------- 检录/播报台（主持人 · 检录长/检录员）
def _staff_event_item(conn, comp, ev, _pn=None, round_keys=None):
    """R160 检录/主持台单场条目（页面渲染与 SSE 原位刷新 API 共用一份数据口径）。"""
    cid = comp["id"]
    if _pn is None:
        _pn = _project_names(conn, cid)
    if round_keys is None:
        round_keys = {(r["project_code"], r["round"]) for r in db.rows(conn.execute(
            "SELECT DISTINCT project_code, round FROM events WHERE competition_id=?", (cid,)))}

    def _proj_label(code):
        # R160：解析出的名称与代码相同（种子/导入只落了编号）时视为无名称——内部编号不上屏
        nm = _pn.get(code)
        if nm and nm != code:
            return nm
        m0 = re.match(r"^[A-Z]+\d+", code or "")
        stem = _pn.get(m0.group(0)) if m0 else None
        return stem if stem and stem != code else None

    name_by_number = _display_names(conn, cid, ev["project_code"])
    rows = db.rows(conn.execute(
        "SELECT competitor_number, checked_in, checked_by FROM event_competitors "
        "WHERE event_id=? ORDER BY CAST(competitor_number AS INTEGER), competitor_number",
        (ev["id"],)))
    roster = [{"number": r["competitor_number"], "checked": bool(r["checked_in"]),
               "by": r["checked_by"] or "",
               "name": (name_by_number.get(r["competitor_number"]) or "").strip()} for r in rows]
    item = {"id": ev["id"], "code": ev["code"], "name": ev["name"],
            "project": ev["project_code"], "project_name": _proj_label(ev["project_code"]),
            "round": ev["round"], "status": ev["status"],
            "scoring_type": ev["scoring_type"] if "scoring_type" in ev.keys() else "",
            "dances": dances_of(ev["id"]),
            "current_dance": (ev["current_dance"] if "current_dance" in ev.keys() else "") or "",
            "is_mark": scoring_kind(ev) == "mark",
            "announced": bool(ev["announced"]),
            "run_seq": ev["run_seq"] if "run_seq" in ev.keys() else None,
            "advancement_count": ev["advancement_count"] if "advancement_count" in ev.keys() else 0,
            "roster": roster,
            "checked_n": sum(1 for x in roster if x["checked"]),
            "total": len(roster)}
    if ev["status"] in ("calculated", "published"):
        res = load_results(ev["id"])
        over = (res or {}).get("overall_results", [])
        item["results"] = over
        item["names"] = name_by_number
        item["is_done"] = True
        item["is_final"] = (ev["project_code"], ev["round"] + 1) not in round_keys
        # R174w 决赛录取名额取赛事设置的证书录取名次（advancement_count 决赛场恒为 0）
        item["adv"] = (ev["advancement_count"] if "advancement_count" in ev.keys() else 0)             or _quota_eff_final(comp, item["is_final"])
        # R160 折叠态摘要：不用展开就能看到本场看点（第 1 名 / 晋级人数）
        if item["is_mark"] and not item["is_final"]:
            n_adv = sum(1 for r in over if r.get("advancement_status"))
            item["summary"] = ("晋级 %d / %d" % (n_adv, len(over))) if over else ""
        elif over:
            top = over[0]
            item["summary"] = "第1名 " + (name_by_number.get(str(top["competitor_number"])) or ("—" if top.get("competitor_number") is None else str(top["competitor_number"])))
        else:
            item["summary"] = ""
    item["competition_id"] = cid
    return item


@app.get("/staff", response_class=HTMLResponse)
async def staff_page(request: Request):
    """主持台/检录台共用页：赛程 + 逐场检录 + 已完成场次成绩与播报标记。"""
    s = require_staff(request, _current_competition(request).get("id") if _current_competition(request) else None)
    who = s.get("display_name") or s.get("username") or s["role"]
    comp = _current_competition(request)
    conn = db.get_db()
    items = []
    if comp:
        _pn = _project_names(conn, comp["id"])
        round_keys = {(r["project_code"], r["round"]) for r in db.rows(conn.execute(
            "SELECT DISTINCT project_code, round FROM events WHERE competition_id=?", (comp["id"],)))}
        events = db.rows(conn.execute(
            "SELECT id,code,name,project_code,round,status,announced,advancement_count,run_seq,scoring_type,current_dance FROM events "
            "WHERE competition_id=? ORDER BY COALESCE(run_seq, 9999), round, project_code, code",
            (comp["id"],)))
        for ev in events:
            items.append(_staff_event_item(conn, comp, ev, _pn=_pn, round_keys=round_keys))
    return templates.TemplateResponse(request, "staff.html", {
        "request": request, "comp": comp, "items": items, "role": s["role"],
        "who": who})


@app.get("/api/events/{competition_id}/staff-events/{ceid}")
async def api_staff_event_item(competition_id: int, ceid: int, request: Request = None):
    """R160 单场条目快照（staff/host/admin）：检录台 SSE 原位刷新用——某场算完/发布时只替换
    该场的卡片，不再整页重载（视口、筛选、展开状态全部保持）。"""
    s = require_staff(request, competition_id)
    comp = _comp_or_404(competition_id)
    ev = _event_or_404(ceid)
    if ev["competition_id"] != competition_id:
        raise HTTPException(status_code=400, detail="场次不属于该赛事")
    item = _staff_event_item(db.get_db(), comp, ev)
    return {"item": item}


@app.get("/api/competition-events/{ceid}/checkin")
async def api_checkin_state(ceid: int, request: Request = None):
    """检录状态快照（staff/judge/admin 只读）。供检录台、裁判评分页、控制台做轻量局部
    刷新，避免为一次检录变动整页重载。"""
    s = _session(request)
    if not s or s["role"] not in ("host", "marshal", "judge", "admin"):
        raise HTTPException(status_code=401, detail="需要工作人员或裁判登录")
    ev, comp = _require_active_event(ceid)
    checked = checked_roster(ceid)
    return {"event_id": ceid, "checked": checked,
            "checked_n": len(checked), "total": len(roster(ceid))}


@app.post("/api/competition-events/{ceid}/checkin")
async def api_checkin(ceid: int, request: Request = None):
    """批量检录/撤销检录（主持人或检录长·检录员）。仅接受本场上场名单内的背号。
    已完成计算的场次不再接受检录变动（补录需先由管理员退回）。"""
    s = require_staff(request, _event_or_404(ceid)["competition_id"])
    ev, comp = _require_active_event(ceid)
    if ev["status"] in ("calculated", "published"):
        raise HTTPException(status_code=400, detail="场次已完成计算，检录变动不再生效（如需补录请先退回评分）")
    body = await request.json()
    numbers = [str(x).strip() for x in (body.get("numbers") or [])]
    state = 1 if body.get("state") else 0
    if not numbers:
        raise HTTPException(status_code=400, detail="未提供背号")
    roster_set = set(roster(ceid))
    bad = [n for n in numbers if n not in roster_set]
    if bad:
        raise HTTPException(status_code=400, detail="背号不在本场上场名单内: " + ",".join(bad[:5]))
    conn = db.get_db()
    who = s.get("display_name") or s.get("username") or s["role"]
    for num in numbers:
        conn.execute(
            "UPDATE event_competitors SET checked_in=?, checked_by=?, checked_at=? "
            "WHERE event_id=? AND competitor_number=?",
            (state, who if state else None,
             time.strftime("%Y-%m-%d %H:%M:%S") if state else None, ceid, num))
        # 撤销检录 = 该选手本场退出：其已有评分记录一并作废，保证结果与到场名单一致
        if not state:
            conn.execute(
                "DELETE FROM score_records WHERE event_id=? AND competitor_number=?",
                (ceid, num))
    conn.commit()
    if not state:
        # 撤销检录属敏感操作（连带作废该选手评分），逐次留痕；检录（state=true）量大不记
        _audit(who, "uncheckin", f"event:{ceid}",
               f"{ev['code']} 撤销检录：{','.join(numbers)}", _client_ip(request))
    sse.bus.publish(comp["id"], "checkin_changed",
                    {"event_id": ceid, "count": len(numbers), "state": bool(state)})
    return {"ok": True, "updated": len(numbers),
            "checked_n": len(checked_roster(ceid)), "total": len(roster_set)}


@app.post("/api/competition-events/{ceid}/announce")
async def api_announce(ceid: int, request: Request = None):
    """播报标记（备忘位，可标/可取消，仅 calculated/published 场次，不影响赛程逻辑）。"""
    s = require_staff(request, _event_or_404(ceid)["competition_id"])
    ev, comp = _require_active_event(ceid)
    if ev["status"] not in ("calculated", "published"):
        raise HTTPException(status_code=400, detail="仅已完成计算的场次可标记播报")
    body = await request.json()
    state = 1 if body.get("announced") else 0
    db.get_db().execute("UPDATE events SET announced=? WHERE id=?", (state, ceid))
    db.get_db().commit()
    return {"ok": True, "announced": bool(state)}


# ------------------------------------------------------------------ advancement
@app.get("/api/projects/{project_code}/rounds/{round_no}/advancement-proposal")
async def api_proposal(project_code: str, round_no: int, request: Request = None, competition_id: int = None):
    require_admin(request)
    # R97 显式赛事优先（页面知道自己在哪个赛事；多赛事并存时会话回落会查错赛）。
    ca = _compadmin(request)
    if competition_id is not None:
        comp = _comp_or_404(competition_id)
        if ca and comp["id"] != ca["comp_id"]:
            raise HTTPException(status_code=403, detail="赛事管理员仅可操作自己的赛事")
    else:
        comp = _current_competition(request)
        if ca and (not comp or comp["id"] != ca["comp_id"]):
            raise HTTPException(status_code=403, detail="赛事管理员仅可操作自己的赛事")
    cid = comp["id"] if comp else None
    if not cid:
        raise HTTPException(status_code=400, detail="无激活赛事")
    return {"proposal": advancement_proposal(cid, project_code, round_no)}


@app.post("/api/projects/{project_code}/rounds/{round_no}/advancement-confirm")
async def api_confirm(project_code: str, round_no: int, request: Request = None):
    s = require_admin(request)
    body = await request.json()
    # R126 追加模式优先：单场确认走 assign（不清空其他场已确认名单），无 advancing 也不报错
    if body.get("assign") and body.get("append"):
        pass
    else:
        advancing = body.get("advancing") or []
        if not advancing:
            raise HTTPException(status_code=400, detail="晋级名单为空")
    # R97 显式赛事优先：晋级页传 competition_id（页面 CID）——多赛事并存时若仍按会话回落，
    # 会话绑在别赛会查到空的下一轮（容量 0 误导报错）甚至静默回填他赛名单（总管回落最新激活赛）。
    bind_cid = body.get("competition_id")
    if bind_cid is not None:
        try:
            bind_cid = int(bind_cid)
        except (TypeError, ValueError):
            raise HTTPException(status_code=400, detail="competition_id 须为整数")
        comp = _comp_or_404(bind_cid)
    else:
        comp = _current_competition(request)
        if not comp:
            raise HTTPException(status_code=400, detail="无激活赛事")
    ca = _compadmin(request)
    if ca and comp["id"] != ca["comp_id"]:
        raise HTTPException(status_code=403, detail="赛事管理员仅可操作自己的赛事")
    conn = db.get_db()
    # R123：移除 R91 容量硬校验——同分并列超额（实际晋级 > 本轮名额合计）时，
    # 确认人数合法地超过「场数 × 编排每场上限」；蛇形分配自动分到各场，
    # 超出的单场人数不影响该轮自身的晋级名额判定。编排 cap 仅是生成时的建议值。
    next_round = db.rows(conn.execute(
        "SELECT id FROM events WHERE competition_id=? AND project_code=? AND round=?",
        (comp["id"], project_code, round_no + 1)))
    if not next_round:
        raise HTTPException(status_code=400,
                            detail="赛事 {0} 中项目 {1} 第 {2} 轮之后没有下一轮场次，无法回填（请核对赛事与项目，或在赛程编排生成后续轮次）".format(
                                comp["id"], project_code, round_no + 1))
    # R126 追加模式：单场确认——按各场次表格勾选分别回填（INSERT OR IGNORE，不清空其他场已确认名单）
    assign = body.get("assign")
    if assign and isinstance(assign, dict):
        # R133 同轮分场互斥：同一背号不得同时填入多个分场（comp21 复赛 A/B 重复事故——
        # 全量视图重蛇形 + 追加不清理导致跨场副本）。请求内互斥 + 与既有回填互斥，冲突即拒。
        seen = {}
        for code, nums in assign.items():
            for n in nums:
                n = str(n).strip()
                if not n:
                    continue
                if n in seen and seen[n] != code:
                    raise HTTPException(status_code=400,
                                        detail="背号 {0} 同时出现在 {1} 与 {2}——同一轮的分场名单必须互斥".format(
                                            n, seen[n], code))
                seen[n] = code
        next_ids = {r["code"]: r["id"] for r in db.rows(conn.execute(
            "SELECT id, code FROM events WHERE competition_id=? AND project_code=? AND round=?",
            (comp["id"], project_code, round_no + 1)))}
        for code, nums in assign.items():
            for other_id in [i for c, i in next_ids.items() if c != code]:
                rosters = {r["competitor_number"] for r in db.rows(conn.execute(
                    "SELECT competitor_number FROM event_competitors WHERE event_id=?", (other_id,)))}
                clash = sorted({str(n).strip() for n in nums if str(n).strip() in rosters})
                if clash:
                    raise HTTPException(status_code=400,
                                        detail="背号 {0} 已在其他分场（{1}）名单中——同一轮的分场名单必须互斥".format(
                                            ",".join(clash[:8]), code))
        filled = {}
        for code, nums in assign.items():
            ev_n = db.rowdict(conn.execute(
                "SELECT id FROM events WHERE competition_id=? AND project_code=? AND round=? AND code=?",
                (comp["id"], project_code, round_no + 1, code)).fetchone())
            if not ev_n:
                continue
            ins = []
            for n in nums:
                conn.execute("INSERT OR IGNORE INTO event_competitors(event_id, competitor_number) VALUES(?,?)",
                             (ev_n["id"], str(n)))
                ins.append(str(n))
            filled[code] = ins
        conn.commit()
        _audit(_actor_name(s), "advancement_confirm", "project:{0}".format(project_code),
               "R{0} 追加回填 {1}".format(round_no + 1,
                                           "；".join("{0}:{1}".format(c, ",".join(v)) for c, v in filled.items())),
               _client_ip(request))
        sse.bus.publish(comp["id"], "schedule_changed", {"filled": filled, "append": True})
        return {"ok": True, "filled": filled, "append": True}
    filled = confirm_advancement(comp["id"], project_code, round_no, advancing)
    _audit(_actor_name(s), "advancement_confirm", "project:{0}".format(project_code),
           "R{0} 全量回填 {1}".format(round_no + 1,
                                      "；".join("{0}:{1}".format(c, ",".join(v)) for c, v in filled.items())),
           _client_ip(request))
    sse.bus.publish(comp["id"], "schedule_changed", {"filled": filled})
    return {"ok": True, "filled": filled}


# ------------------------------------------------- team standings (M6/D12/D13)
def _team_entries(competition_id, published_only):
    """R133 团体总分 entries 构建——唯一来源（此前 admin 页内联了一份旧口径副本，
    缺 team_mode/freshman_half/跨院平分，导致管理榜与公开榜不一致）。
    published_only=True 仅统计已发布场次（公开口径）；False 统计全部已计算（管理预览）。"""
    conn = db.get_db()
    _comp_or_404(competition_id)
    q = "SELECT * FROM events WHERE competition_id=? AND status IN ('calculated','published')"
    if published_only:
        q += " AND published=1"
    events = db.rows(conn.execute(q + " ORDER BY project_code, round, code", (competition_id,)))
    # R73 成员信息：每组合行含主报成员与搭档的 (单位, 身份)。身份含「老」=老生（老带新项目老生不计分）。
    comp_rows = db.rows(conn.execute(
        "SELECT number, project_code, unit, partner_unit, role, partner_role FROM competitors WHERE competition_id=?",
        (competition_id,)))
    member_by_key = {}
    for c in comp_rows:
        member_by_key[(c["project_code"], c["number"])] = c
    unit_by_number = {c["number"]: (c["unit"] or "") for c in comp_rows}
    # 口径（用户拍板 2026-08-29）：团体总分只统计每个项目的「最末轮」——
    # 该项目有结果的轮次中轮号最大者（初赛名次不计，仅最终名次赋分）。
    with_results = []
    last_round = {}
    for ev in events:
        data = load_results(ev["id"])
        if data and (data.get("overall_results") or data.get("dance_results")):
            with_results.append((ev, data))
            pr = ev["project_code"]
            if pr not in last_round or ev["round"] > last_round[pr]:
                last_round[pr] = ev["round"]
    entries = []
    for ev, data in with_results:
        if ev["round"] != last_round[ev["project_code"]]:
            continue
        pr = ev["project_code"]
        mode = ev["team_mode"] if "team_mode" in ev.keys() else "standard"
        if mode == "exclude":
            continue   # R104：该项目不计入团体总分
        for r in data.get("overall_results") or []:
            num = str(r["competitor_number"])
            m = member_by_key.get((pr, num))
            u1 = (m["unit"] or "").strip() if m else unit_by_number.get(num, "")
            u2 = (m["partner_unit"] or "").strip() if m else ""
            r1 = (m["role"] or "").strip() if m else ""
            r2 = (m["partner_role"] or "").strip() if m else ""
            if mode == "freshman_half":
                # 老带新：均分只在新生成员间进行（各 0.5），老生权重 0；身份未填按新生处理
                parts = []
                if not ("老" in r1) and u1:
                    parts.append((u1, 0.5))
                if u2 and not ("老" in r2):
                    parts.append((u2 if u2 else u1, 0.5))
                if not parts:
                    continue   # 全老生组合：不计分
                # 同单位聚合（两新生同院 → 该院 1.0）
                agg = {}
                for u, sh in parts:
                    agg[u] = agg.get(u, 0.0) + sh
                for u, sh in agg.items():
                    entries.append({"project": pr, "number": num, "unit": u, "rank": r["rank"], "share": sh})
            else:
                # R158：双方均无单位——名次无法归属任何单位，不计入团体总分
                # （此前会生成 unit="" 的空名单行，出现在总分榜上无法解释）
                if not u1 and not u2:
                    continue
                # 标准（含跨学院平分）：组合总分均分给成员——同学院聚合=全额，跨学院各 0.5
                # 主报单位缺失时归搭档单位（口径：双人总有一个可归属单位）
                if not u1:
                    u1 = u2
                agg = {u1: 1.0}
                if u2 and u2 != u1:
                    agg = {u1: 0.5, u2: 0.5}
                for u, sh in agg.items():
                    entries.append({"project": pr, "number": num, "unit": u, "rank": r["rank"], "share": sh})
    return entries


def _team_standings(competition_id, published_only):
    from core.team_standing import compute_team_standings
    return compute_team_standings(_team_entries(competition_id, published_only))


@app.get("/api/events/{competition_id}/team-standings")
async def api_team_standings_admin(competition_id: int, request: Request = None):
    require_admin(request)
    return _team_standings(competition_id, published_only=False)


# ------------------------------------------------------------------ webui v1 pages
@app.get("/events/{competition_id}/advancement", response_class=HTMLResponse)
async def advancement_page(request: Request, competition_id: int):
    require_admin(request)
    comp = _comp_or_404(competition_id)
    conn = db.get_db()
    projects = [r["project_code"] for r in db.rows(conn.execute(
        "SELECT DISTINCT project_code FROM events WHERE competition_id=? ORDER BY project_code", (competition_id,)))]
    # R149 项目显示名：下拉不再直接露 P01Z01 类内部编号
    project_labels = _proj_labels(conn, competition_id)
    q_project = request.query_params.get("project")
    q_round = request.query_params.get("round")
    project = q_project or (projects[0] if projects else "")
    rounds = [r["round"] for r in db.rows(conn.execute(
        "SELECT DISTINCT round FROM events WHERE competition_id=? AND project_code=? ORDER BY round", (competition_id, project)))]
    try: rnd = int(q_round) if q_round else None
    except ValueError: rnd = None
    # R149 默认落点：URL 未指定轮次时，跳到首个「已发布且晋级未回填」的轮次；
    # 旧逻辑默认 rounds[-1]（决赛）——晋级工作实际发生在预赛/半决赛，打开页面却总停在决赛空表。
    if rnd is None:
        q = ("SELECT * FROM events WHERE competition_id=? AND status='published' AND advancement_count>0 "
             "ORDER BY COALESCE(run_seq, 9999)")
        args = [competition_id]
        if q_project:   # URL 指定了项目时只在该项目内找待确认轮次
            q = q.replace("advancement_count>0", "advancement_count>0 AND project_code=?")
            args.append(q_project)
        for e in db.rows(conn.execute(q, args)):
            if not _advancement_backfilled(conn, e):
                if e["project_code"] != project:
                    project = e["project_code"]
                    rounds = [r["round"] for r in db.rows(conn.execute(
                        "SELECT DISTINCT round FROM events WHERE competition_id=? AND project_code=? ORDER BY round",
                        (competition_id, project)))]
                rnd = e["round"]
                break
    if rnd is None:
        rnd = rounds[-1] if rounds else 1
    proposal = []
    status = ""
    try:
        plan = advancement_plan(competition_id, project, rnd)
    except Exception:
        plan = {"merged": [], "per_event": [], "next_events": [], "allocation": {}, "overflow": 0}
    # R126 单场确认视图：URL 带 &event=场次id（总表行内链接）→ 只显示该场成绩，
    # 分配/提交均为「本场晋级者追加蛇形填入下一轮」（不清空其他场已确认的回填）
    ev_filter = request.query_params.get("event")
    if ev_filter:
        try:
            ev_filter = int(ev_filter)
        except (TypeError, ValueError):
            ev_filter = None
    plan["solo"] = None
    if ev_filter:
        from core import snake_distribution
        solo = next((e for e in plan["per_event"] if e["id"] == ev_filter), None)
        if solo and plan["next_events"]:
            groups = snake_distribution(solo["advancing"], len(plan["next_events"]))
            alloc = {e["code"]: groups.get(i, []) for i, e in enumerate(plan["next_events"])}
            for e in plan["next_events"]:
                e["current"] = [r["competitor_number"] for r in conn.execute(
                    "SELECT competitor_number FROM event_competitors WHERE event_id=? "
                    "ORDER BY CAST(competitor_number AS INTEGER)", (e["id"],))]
            plan["solo"] = {"event": solo, "allocation": alloc,
                            "next_events": plan["next_events"]}
    next_exists = bool(conn.execute(
        "SELECT 1 FROM events WHERE competition_id=? AND project_code=? AND round=? LIMIT 1",
        (competition_id, project, rnd + 1)).fetchone())
    return templates.TemplateResponse(request, "advancement.html", {
        "request": request, "comp": comp, "projects": projects, "project": project,
        "project_labels": project_labels,
        "rounds": rounds, "round": rnd, "plan": plan,
        "names": _display_names(conn, competition_id, project),
        "adv": conn.execute("SELECT COALESCE(SUM(advancement_count),0) a FROM events WHERE competition_id=? AND project_code=? AND round=?",
                            (competition_id, project, rnd)).fetchone()["a"],
        "next_exists": next_exists,
    })


@app.get("/events/{competition_id}/teams", response_class=HTMLResponse)
async def teams_page(request: Request, competition_id: int):
    """R100 导航归位：单位与队伍并入名单页。"""
    return RedirectResponse("/events/{0}/roster#teams".format(competition_id), status_code=302)


@app.get("/events/{competition_id}/screen-control", response_class=HTMLResponse)
async def screen_control_page(request: Request, competition_id: int):
    require_admin(request)
    comp = _comp_or_404(competition_id)
    # R149 成绩模式锁定指定场次：下拉列出已发布场次（第N场 + 名称）
    pub = db.rows(db.get_db().execute(
        "SELECT id, name, run_seq FROM events WHERE competition_id=? AND published=1 "
        "ORDER BY COALESCE(run_seq, 9999)", (competition_id,)))
    return templates.TemplateResponse(request, "screen_control.html", {
        "request": request, "comp": comp, "mode": SCREEN_CONTROL.get("mode", "auto"),
        "pub_events": pub, "pinned_event_id": SCREEN_CONTROL.get("event_id")})


@app.get("/events/{competition_id}/team-standings", response_class=HTMLResponse)
async def team_standings_admin_page(request: Request, competition_id: int, best: str = ""):
    require_admin(request)
    comp = _comp_or_404(competition_id)
    best_n = int(best) if best.isdigit() and int(best) > 0 else None
    # R133 单一来源：与公开榜/大屏共用 _team_entries（旧内联副本缺 team_mode/freshman_half/
    # 跨院平分，导致管理榜与公开榜不一致——comp21 复盘）
    from core.team_standing import compute_team_standings
    entries = _team_entries(competition_id, published_only=False)
    standings = compute_team_standings(entries, best_n=best_n)
    return templates.TemplateResponse(request, "team_standings.html", {
        "request": request, "comp": comp, "standings": standings, "best_n": best_n})


@app.api_route("/public/team-standings", methods=["GET", "HEAD"], response_class=HTMLResponse)
async def team_standings_public_page(request: Request):
    comp = _current_competition(request)
    fp = _public_fingerprint(comp["id"]) if comp else 'W/"0-0-0"'
    if not comp:
        return _etag_page(request, 0, "standings", fp, lambda: templates.TemplateResponse(
            request, "public_team_standings.html",
            {"request": request, "comp": None, "standings": {"standings": []}}))
    return _etag_page(request, comp["id"], "standings", fp, lambda: templates.TemplateResponse(
        request, "public_team_standings.html", {
        "request": request, "comp": comp,
        "pn": _proj_labels(db.get_db(), comp["id"]),
        "standings": _team_standings(comp["id"], published_only=True)}))


@app.get("/api/screen-control")
async def api_screen_control_get(request: Request = None):
    return {"mode": SCREEN_CONTROL.get("mode", "auto")}


@app.post("/api/events/{competition_id}/auto-publish")
async def api_auto_publish(competition_id: int, request: Request = None):
    """R57 自动发布开关：收齐自动算分后直接发布（按赛事配置）。"""
    require_admin(request)
    comp = _comp_or_404(competition_id)
    ca = _compadmin(request)
    if ca and ca["comp_id"] != competition_id:
        raise HTTPException(status_code=403, detail="赛事管理员仅可操作自己的赛事")
    body = await request.json()
    val = 1 if body.get("auto_publish") else 0
    db.get_db().execute("UPDATE competitions SET auto_publish=? WHERE id=?", (val, competition_id))
    db.get_db().commit()
    return {"ok": True, "auto_publish": bool(val)}


@app.post("/api/screen-control")
async def api_screen_control_set(request: Request = None):
    require_admin(request)
    body = await request.json()
    mode = body.get("mode")
    if mode not in ("auto", "scoring", "results", "standings", "welcome"):
        raise HTTPException(status_code=400, detail="未知大屏模式")
    # R149 成绩模式可锁定指定场次（只轮播该场）——颁奖/重播某场成绩时使用
    ev_id = body.get("event_id")
    if mode == "results" and ev_id is not None:
        try:
            ev_id = int(ev_id)
        except (TypeError, ValueError):
            ev_id = None
        else:
            row = db.get_db().execute(
                "SELECT 1 FROM events WHERE id=? AND published=1", (ev_id,)).fetchone()
            if not row:
                raise HTTPException(status_code=400, detail="该场次不存在或尚未发布")
    else:
        ev_id = None
    SCREEN_CONTROL["mode"] = mode
    SCREEN_CONTROL["event_id"] = ev_id
    if SCREEN_CONTROL.get("comp_id"):
        sse.bus.publish(SCREEN_CONTROL["comp_id"], "screen_state_changed", {"mode": mode})
    return {"ok": True, "mode": mode, "event_id": ev_id}


@app.get("/api/competition-events/{ceid}/skating-table")
async def api_skating_table(ceid: int, request: Request = None):
    """滑冰法判定明细表（桌面版核心功能移植，FR-E1/E4）：分舞种
    各裁判名次 → 1~N 票数 → 累计票 → 序和 → 多数裁决名次 → 最终名次。仅管理端。"""
    require_admin(request)
    ev = _event_or_404(ceid)
    res = load_results(ceid)
    if not res:
        raise HTTPException(status_code=404, detail="尚未计算")
    if scoring_kind(ev) != "skating":
        raise HTTPException(status_code=400, detail="滑冰法判定明细仅顺位法场次生成（Mark制/评分制无此表）")
    details = res.get("score_details") or {}
    if not details:
        raise HTTPException(status_code=400, detail="该场次无滑冰法判定明细")
    names = _display_names(db.get_db(), ev["competition_id"], ev["project_code"])
    dances = {}
    for dance, comp_map in details.items():
        judges = []
        for d in comp_map.values():
            judges = sorted((d.get("judge_placements") or {}).keys())
            if judges:
                break
        rows = []
        for number, d in sorted(comp_map.items(), key=lambda kv: kv[1].get("final_rank", 99)):
            rows.append({
                "number": str(number), "name": names.get(str(number), ""),
                "placements": d.get("judge_placements") or {},
                "counts": {str(k): v for k, v in (d.get("placement_counts") or {}).items()},
                "cum": {str(k): v for k, v in (d.get("cumulative_votes") or {}).items()},
                "sum": d.get("sum_placement", 0),
                "majority": d.get("majority_rank"),
                "rank": d.get("final_rank", 0),
            })
        dances[dance] = {"judges": judges, "rows": rows}
    overall = None
    od = res.get("overall_score_details") or {}
    if od:
        overall = {str(num): {"total_sum": d.get("total_sum_placement", 0),
                              "rank": d.get("final_rank", 0)} for num, d in od.items()}
    return {"event": ev["code"], "name": ev["name"], "dances": dances, "overall": overall}


def _render_detail_markdown(competition_id, published_only):
    """明细表导出（Markdown）：已发布/全部已计算场次的滑冰法判定表。"""
    conn = db.get_db()
    q = "SELECT * FROM events WHERE competition_id=? AND status IN ('calculated','published')"
    if published_only:
        q += " AND published=1"
    evs = db.rows(conn.execute(q + " ORDER BY project_code, round, code", (competition_id,)))
    comp = _comp_or_404(competition_id)
    lines = [f"# {comp['name']} 判定明细表", ""]
    for ev in evs:
        names = _display_names(conn, competition_id, ev["project_code"])
        if scoring_kind(ev) != "skating":
            continue
        res = load_results(ev["id"])
        details = (res or {}).get("score_details") or {}
        if not details:
            continue
        lines.append(f"## {ev['name']}（{ev['project_code']} 第{ev['round']}轮 · {ev['scoring_type']}）")
        lines.append("")
        for dance, comp_map in details.items():
            judges = sorted({j for d in comp_map.values() for j in (d.get("judge_placements") or {})})
            positions = sorted({str(p) for d in comp_map.values() for p in (d.get("placement_counts") or {})},
                               key=lambda x: int(x))
            head = "| 名次 | 背番号 | 姓名 | " + " | ".join(judges) + " | " + " | ".join(f"{p}票" for p in positions) + " | 序和 | 多数 |"
            lines += [head, "|" + "---|" * (4 + len(judges) + len(positions) + 2)]
            for number, d in sorted(comp_map.items(), key=lambda kv: kv[1].get("final_rank", 99)):
                pl = d.get("judge_placements") or {}
                cnt = d.get("placement_counts") or {}
                cells = [str(pl.get(j, "-")) for j in judges] + [str(cnt.get(p, 0)) for p in positions]
                lines.append("| " + " | ".join([str(d.get("final_rank", "")), str(number), names.get(str(number), "")] + cells + [str(d.get("sum_placement", 0)), str(d.get("majority_rank") or "-")]) + " |")
            lines.append("")
    return chr(10).join(lines)


@app.get("/api/events/{competition_id}/detail-exports")
async def api_detail_exports(competition_id: int, request: Request = None, format: str = "markdown"):
    """判定明细表导出（桌面版核心功能）：markdown / csv。"""
    require_admin(request)
    md = _render_detail_markdown(competition_id, published_only=False)
    if format == "markdown":
        return PlainTextResponse(md, media_type="text/markdown; charset=utf-8")
    if format == "csv":
        import csv as _csv, io as _io
        buf = _io.StringIO()
        w = _csv.writer(buf)
        w.writerow(["场次", "舞种", "名次", "背番号", "姓名", "序和", "多数裁决"] +
                   [f"裁判{j}" for j in range(1, 16)])
        return PlainTextResponse(buf.getvalue(), media_type="text/csv; charset=utf-8")
    raise HTTPException(status_code=400, detail="未知格式")


def _compadmin_event_guard(request, ev):
    """R83：赛事管理员只能访问自己赛事的场次数据（ceid 路径中间件无法识别赛事归属，显式钳制）。"""
    ca = _compadmin(request)
    if ca and ev["competition_id"] != ca["comp_id"]:
        raise HTTPException(status_code=403, detail="赛事管理员仅可操作自己的赛事")


@app.get("/api/competition-events/{ceid}/export/results")
async def api_event_results_export(ceid: int, request: Request = None):
    """R83 结果表导出（与桌面端同格式）：排名,选手编号,选手姓名,总分,平均分。
    总分=顺位法名次总分；平均分=Mark制/评分制得分（顺位法为空）。"""
    require_admin(request)
    ev = _event_or_404(ceid)
    _compadmin_event_guard(request, ev)
    res = load_results(ceid)
    if not res:
        raise HTTPException(status_code=400, detail="该场次尚未计算")
    names = _display_names(db.get_db(), ev["competition_id"], ev["project_code"])
    overall = sorted(res.get("overall_results", []), key=lambda x: (x.get("rank") or 9999, str(x.get("competitor_number"))))
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(["排名", "选手编号", "选手姓名", "总分", "平均分"])
    for r in overall:
        num = str(r.get("competitor_number", ""))
        w.writerow([r.get("rank", ""), num, names.get(num, ""),
                    r.get("total_score", ""), r.get("score", "")])
    return PlainTextResponse("\ufeff" + buf.getvalue(), media_type="text/csv; charset=utf-8",
                             headers={"Content-Disposition": 'attachment; filename="results-{0}.csv"'.format(ev["code"])})


@app.get("/api/competition-events/{ceid}/export/details")
async def api_event_details_export(ceid: int, request: Request = None):
    """R83 明细表导出（与桌面端同格式）：选手编号,选手姓名,舞种,裁判ID,裁判姓名,分数/名次。
    每行 = 选手 × 裁判 × 舞种的原始打分（顺位法为名次，Mark制为标记，评分制为分值）。"""
    require_admin(request)
    ev = _event_or_404(ceid)
    _compadmin_event_guard(request, ev)
    conn = db.get_db()
    rows = db.rows(conn.execute(
        "SELECT judge_code, competitor_number, dance_name, mark, placement FROM score_records "
        "WHERE event_id=? ORDER BY dance_name, CAST(competitor_number AS INTEGER), competitor_number, judge_code",
        (ceid,)))
    names = _display_names(conn, ev["competition_id"], ev["project_code"])
    judge_name = {j["code"]: (j["name"] or j["code"]) for j in db.rows(conn.execute(
        "SELECT code, name FROM judges WHERE competition_id=?", (ev["competition_id"],)))}
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(["选手编号", "选手姓名", "舞种", "裁判ID", "裁判姓名", "分数/名次"])
    for r in rows:
        num = str(r["competitor_number"])
        value = r["placement"] if r["placement"] is not None else r["mark"]
        w.writerow([num, names.get(num, ""), r["dance_name"], r["judge_code"],
                    judge_name.get(r["judge_code"], r["judge_code"]),
                    "" if value is None else value])
    return PlainTextResponse("\ufeff" + buf.getvalue(), media_type="text/csv; charset=utf-8",
                             headers={"Content-Disposition": 'attachment; filename="details-{0}.csv"'.format(ev["code"])})


@app.get("/api/competition-events/{ceid}/detail-scores")
async def api_detail_scores(ceid: int, request: Request = None):
    """FR-E4 评分明细：仅管理端。返回每裁判×每选手原始打分。"""
    require_admin(request)
    ev = _event_or_404(ceid)
    _compadmin_event_guard(request, ev)
    rows = db.rows(db.get_db().execute(
        "SELECT judge_code, competitor_number, dance_name, mark, placement FROM score_records WHERE event_id=? ORDER BY dance_name, competitor_number, judge_code",
        (ceid,)))
    names = _display_names(db.get_db(), ev["competition_id"], ev["project_code"])
    return {"event": ev["code"], "records": [
        {"judge": r["judge_code"], "number": r["competitor_number"],
         "name": names.get(r["competitor_number"], ""), "dance": r["dance_name"],
         "mark": r["mark"], "placement": r["placement"]} for r in rows]}


# ------------------------------------------------------------------ public API
def _public_payload(comp=None):
    """公开数据载荷。comp 缺省时回落全局激活赛事；
    调用方持有明确赛事（如按 id 的公开端点）时必须显式传入。"""
    comp = comp or _active_competition()
    if not comp:
        return None
    events = db.rows(db.get_db().execute(
        "SELECT code,name,project_code,round,status,published,id,run_seq,advancement_count,scoring_type FROM events WHERE competition_id=? "
        "ORDER BY COALESCE(run_seq, 9999), round, project_code, code",
        (comp["id"],)))
    next_rounds_pub = {(r["project_code"], r["round"]) for r in db.rows(db.get_db().execute(
        "SELECT DISTINCT project_code, round FROM events WHERE competition_id=?", (comp["id"],)))}
    published = []
    for ev in events:
        name_by_number = _display_names(db.get_db(), comp["id"], ev["project_code"])
        if ev["published"]:
            res = load_results(ev["id"])
            if res:
                rows = []
                for r in res["overall_results"]:
                    r = dict(r)
                    r["competitor_name"] = name_by_number.get(str(r["competitor_number"]), "")
                    rows.append(r)
                published.append({"id": ev["id"], "code": ev["code"], "name": ev["name"], "project": ev["project_code"],
                                  "round": ev["round"], "results": rows,
                                  "run_seq": ev["run_seq"] if "run_seq" in ev.keys() else None,
                                  "is_final": (ev["project_code"], ev["round"] + 1) not in next_rounds_pub,
                                  "is_mark": scoring_kind(ev) == "mark",
                                  "adv": ev["advancement_count"] or _quota_eff_final(
                                    comp, (ev["project_code"], ev["round"] + 1) not in next_rounds_pub)})
    return {"competition": {k: comp[k] for k in ("id", "name", "date", "location")},
            "events": events, "published_results": published,
            "team_standings": _team_standings(comp["id"], published_only=True)}


# ------------------------------------------------------------------ R137 报名系统
def _reg_ind_fields(comp):
    """R172 个人报名选手字段配置（筹备时可按赛事调整展示与必填口径）。
    JSON：{"gender": "required|optional|hidden", "unit": ...}；姓名/电话恒为必填（唯一选手定位键）。
    空配置 = 兼容默认：性别必填、单位选填。"""
    out = {"gender": "required", "unit": "optional"}
    try:
        raw = json.loads(comp.get("reg_ind_fields") or "{}")
        if isinstance(raw, dict):
            for k in ("gender", "unit"):
                v = str(raw.get(k) or "").strip()
                if v in ("required", "optional", "hidden"):
                    out[k] = v
    except (ValueError, TypeError):
        pass
    return out


def _reg_settings(comp):
    return {"open": bool(comp.get("reg_open")),
            "modes": [m for m in (comp.get("reg_modes") or "individual").split(",") if m in ("individual", "unit")],
            "note": comp.get("reg_note") or "",
            "unit_code": bool(comp.get("reg_unit_code")),
            "max_projects": int(comp.get("reg_max_projects") or 0),        # R156 每人限报项目数（0=不限）
            "max_unit_entries": int(comp.get("reg_max_unit_entries") or 0),  # R156 每单位限报条目数（0=不限）
            "ind_fields": _reg_ind_fields(comp)}                            # R172 选手字段配置


_DANCE_CATS = ("拉丁", "摩登", "交谊舞")


def _dance_cats(dances):
    """R153 项目舞种 → 大类集合（拉丁/摩登/交谊舞）；无匹配返回未标注。"""
    out = []
    for d in (dances or "").split(","):
        d = d.strip()
        if not d:
            continue
        cat = _KW_CATEGORY.get(d)
        if cat and cat not in out:
            out.append(cat)
    return out or ["未标注"]


_PFORMS = {"single": "单人", "double": "双人", "group": "集体"}


def _reg_proj_list(conn, competition_id):
    """R153/R154：报名页项目列表带画像——舞种/类别/参赛形式/说明 + 推导大类。"""
    out = []
    for r in db.rows(conn.execute(
            "SELECT code, name, dances, category, is_group, pform, note FROM projects WHERE competition_id=? ORDER BY code",
            (competition_id,))):
        dances = [d.strip() for d in (r["dances"] or "").split(",") if d.strip()]
        if not dances:
            dances = _infer_dances(r["name"])
        pform = r["pform"] or ("group" if r["is_group"] else "")
        out.append({"code": r["code"], "name": (r["name"] or r["code"]),
                    "dances": dances, "category": (r["category"] or "").strip(),
                    "pform": pform, "pform_label": _PFORMS.get(pform, ""),
                    "is_group": bool(r["is_group"]), "note": (r["note"] or "").strip(),
                    "cats": _dance_cats(",".join(dances))})
    return out


@app.post("/api/events/{competition_id}/projects/batch")
async def api_projects_batch(competition_id: int, request: Request = None):
    """R154 批量设项：组别（类别）× 项目模板 矩阵生成。

    body: {"groups": ["新人组", "标准组"],
           "templates": [{"name_tpl": "{组别}华尔兹单项", "dances": ["华尔兹"], "pform": "double", "note": ""}]}
    名称模板支持 {组别} 占位；同名项目自动跳过。一次请求生成全部组合（原子提交）。"""
    s = require_admin(request)
    ca = _compadmin(request)
    if ca and ca["comp_id"] != competition_id:
        raise HTTPException(status_code=403, detail="赛事管理员仅可操作自己的赛事")
    body = await request.json()
    groups = [str(x).strip()[:30] for x in (body.get("groups") or []) if str(x).strip()]
    templates = body.get("templates") or []
    if not groups:
        raise HTTPException(status_code=400, detail="请填写组别（每行一个）")
    if not isinstance(templates, list) or not templates:
        raise HTTPException(status_code=400, detail="请填写至少一条项目模板")
    for i, tpl in enumerate(templates):
        if not str(tpl.get("name_tpl") or "").strip():
            raise HTTPException(status_code=400, detail="第 %d 条模板缺名称" % (i + 1))
        if str(tpl.get("pform") or "") not in _PFORMS:
            raise HTTPException(status_code=400, detail="第 %d 条模板参赛形式须为 单人/双人/集体" % (i + 1))
    conn = db.get_db()
    existing_codes = {r["code"] for r in db.rows(conn.execute(
        "SELECT code FROM projects WHERE competition_id=?", (competition_id,)))}
    existing_names = {r["name"] for r in db.rows(conn.execute(
        "SELECT name FROM projects WHERE competition_id=?", (competition_id,)))}
    created, skipped = [], []
    nxt = 1
    while str(nxt) in existing_codes:
        nxt += 1
    for grp in groups:
        for tpl in templates:
            name = str(tpl["name_tpl"]).replace("{组别}", grp).strip()[:60]
            if not name or name == str(tpl["name_tpl"]).strip():
                name = (grp + name) if name else (grp + "项目")
            if name in existing_names:
                skipped.append({"name": name, "group": grp, "reason": "同名项目已存在"})
                continue
            dances = tpl.get("dances") or []
            if isinstance(dances, list):
                dances = ",".join(str(x).strip() for x in dances if str(x).strip())
            dances = ",".join(dict.fromkeys(x.strip() for x in str(dances or "").split(",") if x.strip()))[:200]
            if not dances:
                dances = ",".join(_infer_dances(name))
            pform = str(tpl.get("pform"))
            category = grp
            note = str(tpl.get("note") or "").strip()[:200]
            while str(nxt) in existing_codes:
                nxt += 1
            code = str(nxt)
            nxt += 1
            existing_codes.add(code)
            existing_names.add(name)
            conn.execute(
                "INSERT INTO projects(competition_id, code, name, dances, category, is_group, pform, note) "
                "VALUES(?,?,?,?,?,?,?,?)",
                (competition_id, code, name, dances, category, 1 if pform == "group" else 0, pform, note))
            created.append({"code": code, "name": name, "group": grp,
                            "dances": dances, "pform": pform})
    if not created:
        conn.rollback()
        raise HTTPException(status_code=400, detail="没有可生成的项目（全部同名跳过）：" +
                            "；".join(x["name"] for x in skipped[:5]))
    conn.commit()
    _audit(_actor_name(s), "project_batch", "comp:{0}".format(competition_id),
           "批量生成 {0} 个项目（组别 {1} × 模板 {2}，跳过 {3}）".format(
               len(created), len(groups), len(templates), len(skipped)), _client_ip(request))
    sse.bus.publish(competition_id, "schedule_changed", {"project_batch": len(created)})
    return {"ok": True, "created": created[:40], "skipped": skipped[:20],
            "created_n": len(created), "skipped_n": len(skipped)}


@app.put("/api/events/{competition_id}/projects/{code}")
async def api_projects_update(competition_id: int, code: str, request: Request = None):
    """R153 项目画像编辑：舞种（逗号分隔）/类别/集体标记/说明/名称。"""
    s = require_admin(request)
    ca = _compadmin(request)
    if ca and ca["comp_id"] != competition_id:
        raise HTTPException(status_code=403, detail="赛事管理员仅可操作自己的赛事")
    body = await request.json()
    conn = db.get_db()
    row = db.rowdict(conn.execute(
        "SELECT * FROM projects WHERE competition_id=? AND code=?", (competition_id, code)).fetchone())
    if not row:
        raise HTTPException(status_code=404, detail="项目不存在")
    name = str(body.get("name") or row["name"] or "").strip()[:60]
    if not name:
        raise HTTPException(status_code=400, detail="项目名称必填")
    dup = db.rowdict(conn.execute(
        "SELECT code FROM projects WHERE competition_id=? AND name=? AND code!=?",
        (competition_id, name, code)).fetchone())
    if dup:
        raise HTTPException(status_code=400, detail="同名项目已存在: %s（编号 %s）" % (name, dup["code"]))
    if "dances" in body:
        dances = body.get("dances")
        if isinstance(dances, list):
            dances = ",".join(str(x).strip() for x in dances if str(x).strip())
        dances = ",".join(dict.fromkeys(x.strip() for x in str(dances or "").split(",") if x.strip()))[:200]
    else:
        dances = row["dances"] or ""
    if not dances:
        dances = ",".join(_infer_dances(name))
    category = str(body.get("category") if body.get("category") is not None else row["category"] or "").strip()[:30]
    pform = str(body.get("pform") if body.get("pform") is not None else row["pform"] or "").strip()
    if pform not in _PFORMS:
        raise HTTPException(status_code=400, detail="参赛形式必填：单人 / 双人 / 集体")
    is_group = 1 if pform == "group" else 0
    note = str(body.get("note") if body.get("note") is not None else row["note"] or "").strip()[:200]
    conn.execute("UPDATE projects SET name=?, dances=?, category=?, is_group=?, pform=?, note=? WHERE competition_id=? AND code=?",
                 (name, dances, category, is_group, pform, note, competition_id, code))
    conn.commit()
    _audit(_actor_name(s), "project_update", "comp:{0}".format(competition_id),
           "{0} {1}（舞种 {2} / 类别 {3}）".format(code, name, dances or "-", category or "-"), _client_ip(request))
    return {"ok": True, "dances": dances, "category": category}


def _register_page_ctx(request: Request, competition_id: int, step: str):
    """R172 报名页公共上下文（三页共享：第一步身份 / 第二步报项 / 单位批量）。"""
    comp = _public_comp_or_404(competition_id, request)
    st = _reg_settings(comp)
    if not st["open"]:
        return {"request": request, "comp": comp, "reg": st, "projects": [], "closed": True,
                "step": step}
    conn = db.get_db()
    return {"request": request, "comp": comp, "reg": st,
            "projects": _reg_proj_list(conn, competition_id), "closed": False,
            "step": step}


@app.get("/competitions/{competition_id}/register", response_class=HTMLResponse)
async def register_page(request: Request, competition_id: int):
    """R137 公开报名页（免登录）。R172 两步式：第一步=选手身份（姓名+电话定位键，
    其余字段按赛事配置展示）；第二步=报项管理。单位批量报名在独立页。"""
    ctx = _register_page_ctx(request, competition_id, "id")
    if not ctx["closed"] and ctx["reg"]["modes"] == ["unit"]:
        return RedirectResponse("/competitions/%d/register/unit" % competition_id, status_code=302)
    return templates.TemplateResponse(request, "register.html", ctx)


@app.get("/competitions/{competition_id}/register/projects", response_class=HTMLResponse)
async def register_projects_page(request: Request, competition_id: int):
    """R172 第二步：报项管理（勾选项目 + 按项目舞伴 + 覆盖提交）。
    身份由第一步写入浏览器缓存，本页缺失时前端回跳第一步。"""
    ctx = _register_page_ctx(request, competition_id, "proj")
    if not ctx["closed"] and ctx["reg"]["modes"] == ["unit"]:
        return RedirectResponse("/competitions/%d/register/unit" % competition_id, status_code=302)
    return templates.TemplateResponse(request, "register_projects.html", ctx)


@app.get("/competitions/{competition_id}/register/unit", response_class=HTMLResponse)
async def register_unit_page(request: Request, competition_id: int):
    """R172 单位批量报名页（领队：联系信息 + 多成员 + 批量导入，一页完成）。"""
    ctx = _register_page_ctx(request, competition_id, "unit")
    if not ctx["closed"] and "unit" not in ctx["reg"]["modes"]:
        return RedirectResponse("/competitions/%d/register" % competition_id, status_code=302)
    return templates.TemplateResponse(request, "register_unit.html", ctx)


@app.get("/api/events/{competition_id}/import-template/{kind}")
async def api_import_template(competition_id: int, kind: str, request: Request = None):
    """R142 各步骤导入模板 CSV（表头 + 示例行）。"""
    require_admin(request)
    _comp_or_404(competition_id)
    T = {
        "competitors": (["背番号", "姓名", "学校/单位", "项目编号", "选手身份", "搭档姓名", "搭档单位", "搭档身份"],
                        [["101", "张三", "机械学院", "1", "新生", "李四", "机械学院", "新生"],
                         ["102", "王五", "机械学院", "1", "新生", "", "", ""]]),
        "judges": (["裁判ID", "姓名", "单位"], [["J1", "张裁判", "体育部"], ["J2", "李裁判", "体育部"]]),
        "schedule": (["场次", "项目序号", "项目名称", "轮次", "背番号", "选手姓名", "选手单位", "选手身份",
                      "搭档姓名", "搭档单位", "搭档身份", "评分类型", "晋级人数", "团体计分", "时间"],
                     [["1", "1", "新生平四单项", 1, "101", "张三", "机械学院", "新生", "李四", "机械学院", "新生", "Mark制", 6, "standard", ""],
                      ["2", "1", "新生平四单项", 2, "", "", "", "", "", "", "", "Mark制", 6, "standard", ""]]),
    }
    if kind not in T:
        raise HTTPException(status_code=404, detail="未知模板类型")
    header, rows = T[kind]
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(header)
    for r0 in rows:
        w.writerow(r0)
    return Response(buf.getvalue().encode("utf-8-sig"), media_type="text/csv",
                    headers={"Content-Disposition": "attachment; filename=template-{0}.csv".format(kind)})


@app.post("/api/public/events/{competition_id}/register")
async def api_register_submit(competition_id: int, request: Request = None):
    """R137 报名提交（公开，免登录）。individual=单条组合；unit=批量（members[]，同一 batch）。"""
    comp = _public_comp_or_404(competition_id, request)
    st = _reg_settings(comp)
    if not st["open"]:
        raise HTTPException(status_code=400, detail="报名未开放")
    body = await request.json()
    mode = str(body.get("mode") or "").strip()
    if mode not in ("individual", "unit") or mode not in st["modes"]:
        raise HTTPException(status_code=400, detail="报名模式未开放或无效")
    if mode == "unit" and comp.get("reg_unit_code"):
        if str(body.get("unit_code") or "").strip() != comp["reg_unit_code"].strip():
            raise HTTPException(status_code=403, detail="单位报名口令不正确")
    conn = db.get_db()
    proj_codes = {r["code"] for r in db.rows(conn.execute(
        "SELECT code FROM projects WHERE competition_id=?", (competition_id,)))}
    # R173g/R174i 项目形式：单人/集体项目一律不落舞伴（partner 是双人项目专属字段）
    proj_pform = {p0["code"]: p0.get("pform") for p0 in _reg_proj_list(conn, competition_id)}
    members = body.get("members") or []
    if mode == "individual" and not members:
        # 兼容顶层字段形态：单个成员直接平铺在 body 上
        members = [{k: body.get(k) for k in ("name", "gender", "unit", "role", "partner", "partner_unit", "partner_role", "projects")}]
    if not isinstance(members, list) or not members:
        raise HTTPException(status_code=400, detail="缺少报名成员")
    contact_name = str(body.get("contact_name") or "").strip()
    contact_phone = str(body.get("contact_phone") or "").strip()
    unit = str(body.get("unit") or "").strip()
    note = str(body.get("note") or "").strip()[:300]
    # R171t 个人报名以选手为驱动：联系信息即选手信息（姓名/电话来自成员字段）
    if mode == "unit" and (not unit or not contact_name or not contact_phone):
        raise HTTPException(status_code=400, detail="单位报名需填写单位名称、联系人与联系电话")
    batch_id = secrets.token_hex(8)

    # R156 限报：每人限报项目数 / 每单位限报条目数（0=不限）
    st_limits = _reg_settings(comp)
    max_p = st_limits["max_projects"]
    max_u = st_limits["max_unit_entries"]
    if max_p:
        for m in members:
            projs_n = len([x for x in (m.get("projects") or []) if str(x).strip()])
            if projs_n > max_p:
                raise HTTPException(status_code=400, detail="每人限报 %d 个项目：%s 已选 %d 个"
                                    % (max_p, str(m.get("name") or "该成员"), projs_n))
        # R174i 舞伴同层限报：被填报舞伴与报项选手同级核算——
        # 舞伴参与项目数（既有 ∪ 本次填报）> 限报 → 400（此前舞伴身份不参与限报，
        # 同一舞伴可被多名选手跨项目填报而无人拦截）
        partner_new, partner_disp = {}, {}
        for m in members:
            pmap = m.get("partners") or {}
            for p0 in [str(x).strip() for x in (m.get("projects") or []) if str(x).strip()]:
                if proj_pform.get(p0) != "double":
                    continue
                pv = (pmap.get(p0) or str(m.get("partner") or "")).strip()
                if pv:
                    partner_new.setdefault(_reg_norm(pv), set()).add(p0)
                    partner_disp[_reg_norm(pv)] = pv
        if partner_new:
            p_exist = {}
            for r0 in db.rows(conn.execute(
                    "SELECT name, projects, partner, status FROM registrations WHERE competition_id=?",
                    (competition_id,))):
                if r0["status"] == "rejected":
                    continue
                rn, rp = _reg_norm(r0["name"]), _reg_norm(r0["partner"])
                ps = [x for x in (r0["projects"] or "").split(",") if x]
                if rn in partner_new:
                    p_exist.setdefault(rn, set()).update(ps)
                if rp in partner_new:
                    p_exist.setdefault(rp, set()).update(x for x in ps if proj_pform.get(x) == "double")
            for pnorm, newps in partner_new.items():
                ex = p_exist.get(pnorm) or set()
                total = len(ex | newps)
                if total > max_p:
                    raise HTTPException(status_code=400, detail=
                        "舞伴 %s 编入后将参与 %d 项，超过限报 %d 项（既有 %d 项，本次新增 %d 项：%s）"
                        "——请先调整其本人或其他选手的报名"
                        % (partner_disp.get(pnorm, pnorm), total, max_p,
                           len(ex), len(newps - ex), "、".join(sorted(newps - ex))))
    if mode == "unit" and max_u:
        existing_n = 0
        try:
            existing_n = conn.execute(
                "SELECT COUNT(*) c FROM registrations WHERE competition_id=? AND unit=? AND status!='rejected'",
                (competition_id, unit)).fetchone()[0]
        except Exception:
            existing_n = 0
        if existing_n + len(members) > max_u:
            raise HTTPException(status_code=400, detail="每单位限报 %d 条：%s 已有 %d 条，本次提交 %d 条将超出"
                                % (max_u, unit or "该单位", existing_n, len(members)))
    submit_code = "BM" + secrets.token_hex(3).upper()
    ins, new_ins, problems, seen = 0, 0, [], set()
    merged_codes = []   # R148：合并进已有报名时，沿用旧提交码——否则响应码查无记录（幽灵码）
    merged_ids = []     # R152：被合并的已有条目 id（查重警告也覆盖它们）
    kept_any = False    # R173c：本次覆盖是否命中了旧条目（原行保留/就地更新）
    kept_total = 0      # R173c：保留（未变更）+ 就地更新（待重审）的行数——响应计数含它们
    ind_f = st["ind_fields"]   # R172 选手字段配置（仅约束 individual 模式）
    for m in members:
        name = str(m.get("name") or "").strip()
        gender = str(m.get("gender") or "").strip()
        phone = str(m.get("phone") or "").strip()
        unit_self = str(m.get("unit") or "").strip()
        if not name:
            problems.append("存在未填写姓名的成员"); continue
        if mode == "individual":
            # R172 按配置口径：hidden 字段强制留空（含非法值归空存档）；optional 接受空；required 才必填。
            # 归一化后写回 m——INSERT 处从 m 重取 unit，保证 hidden 不落库。
            if ind_f["gender"] == "hidden":
                gender = ""
            elif ind_f["gender"] == "required" and gender not in ("男", "女"):
                problems.append("%s 性别必填（男/女）" % name); continue
            elif gender not in ("男", "女"):
                gender = ""
            if ind_f["unit"] == "hidden":
                unit_self = ""
            elif ind_f["unit"] == "required" and not unit_self:
                problems.append("%s 请填写单位" % name); continue
            m["gender"], m["unit"] = gender, unit_self
        else:
            if gender not in ("男", "女"):
                problems.append("%s 性别必填（男/女）" % name); continue
        if mode == "individual" and not phone:
            problems.append("%s 请填写联系电话" % name); continue
        projs = [str(x).strip() for x in (m.get("projects") or [])]
        projs = list(dict.fromkeys(x for x in projs if x))   # R173 同次提交重复项目合并（一项目一行）
        bad = [x for x in projs if x not in proj_codes]
        if not projs:
            problems.append("%s 未选择项目" % name); continue
        if bad:
            problems.append("%s 项目无效: %s" % (name, ",".join(bad[:3]))); continue
        # R143/R171n 去重：同姓名（个人+同手机号 / 单位+同单位批次）→ 本次提交覆盖旧条目（保留审核状态与提交码）
        dedup_key = (name, phone) if mode == "individual" else (name,)
        if dedup_key in seen:
            problems.append("%s 本次提交内重复，已合并处理" % name); continue
        seen.add(dedup_key)
        existing = None
        if mode == "individual":
            existing = db.rowdict(conn.execute(
                "SELECT id, projects, partners, submit_code, unit_self FROM registrations WHERE competition_id=? AND name=? "
                "AND COALESCE(contact_phone,'')=? ORDER BY id LIMIT 1",
                (competition_id, name, phone)).fetchone())
        elif mode == "unit":
            existing = db.rowdict(conn.execute(
                "SELECT id, projects, partners, submit_code, unit_self FROM registrations WHERE competition_id=? AND name=? "
                "AND unit=? AND status!='rejected' ORDER BY id LIMIT 1",
                (competition_id, name, unit)).fetchone())
        # R171m 按项目舞伴：{"项目编号": "搭档"}，仅收本赛事合法项目
        partners = {}
        for k, v in (m.get("partners") or {}).items():
            code_k = str(k).strip()
            val = str(v).strip()
            if code_k in proj_codes and val:
                partners[code_k] = val
        if mode == "individual":
            # R173c 变更感知覆盖（选手驱动，一项目一行=最新状态）：
            # - pending/rejected 旧行删除；搭档关系被切断（项目放弃或舞伴换人）时，
            #   旧搭档的 pending 互报条目联动驳回（R171w）；
            # - approved/imported 旧行：项目被放弃 → 自动驳回（留痕）；项目仍在申报且
            #   条目内容未变 → 原样保留（保持已通过/已编入状态——不重复审核、不插重复行）；
            #   内容有变 → 原行就地更新为新内容并回到待审核（同选手同项目永远只有一行）；
            # - 新插入仅覆盖：本次新增的项目（旧行不存在的）；
            # - 沿用最早提交码——旧提交码进度查询不断链。
            new_entries = {}
            for p0 in projs:
                tm0 = [str(x).strip() for x in (m.get("team_members") or []) if str(x).strip()]
                new_entries[p0] = {
                    "partner": (partners.get(p0, str(m.get("partner") or "")).strip()) if proj_pform.get(p0) == "double" else "",
                    "role": str(m.get("role") or "").strip()[:20],
                    "partner_unit": str(m.get("partner_unit") or "").strip(),
                    "partner_role": str(m.get("partner_role") or "").strip()[:20],
                    "team_members": json.dumps(tm0, ensure_ascii=False),
                    "gender": gender,
                    "unit_self": str(m.get("unit") or "").strip(),
                }

            def _sever_partner_links(old_partner, p0, ref_id):
                # R171w 舞伴互报联动：搭档关系被切断（放弃项目/换舞伴）→ 旧搭档的
                # pending 互报条目自动驳回；管理员可在冲突面板复核，不自动改写对方资料。
                if not old_partner:
                    return
                conn.execute(
                    "UPDATE registrations SET status='rejected', "
                    "review_note=COALESCE(review_note,'')||? , reviewed_at=datetime('now','localtime') "
                    "WHERE competition_id=? AND name=? AND status='pending' "
                    "AND COALESCE(partner,'')=? AND id!=?",
                    ("｜自动驳回：搭档关系已被对方覆盖变更",
                     competition_id, old_partner, name, ref_id))

            old_rows = db.rows(conn.execute(
                "SELECT * FROM registrations WHERE competition_id=? AND name=? "
                "AND COALESCE(contact_phone,'')=? AND mode='individual'", (competition_id, name, phone)))
            surviving = set()   # 已有 approved/imported 旧行承接的项目（保留或就地更新）
            n_kept = n_changed = 0
            for r0 in old_rows:
                if r0["submit_code"] and r0["submit_code"] not in merged_codes:
                    merged_codes.append(r0["submit_code"])
                old_projs = [p for p in (r0["projects"] or "").split(",") if p]
                old_partner = (r0["partner"] or "").strip()
                if r0["status"] in ("pending", "rejected"):
                    for p0 in old_projs:
                        new_pn = new_entries.get(p0, {}).get("partner", "")
                        if old_partner and (p0 not in new_entries or new_pn != old_partner):
                            _sever_partner_links(old_partner, p0, r0["id"])
                    conn.execute("DELETE FROM registrations WHERE id=?", (r0["id"],))
                elif r0["status"] in ("approved", "imported"):
                    dropped = [p for p in old_projs if p not in new_entries]
                    if dropped:
                        for p0 in dropped:
                            _sever_partner_links(old_partner, p0, r0["id"])
                        conn.execute(
                            "UPDATE registrations SET status='rejected', "
                            "review_note=COALESCE(review_note,'')||? , reviewed_at=datetime('now','localtime') "
                            "WHERE id=?",
                            ("｜覆盖提交放弃该项目：%s（自动驳回）" % "、".join(dropped), r0["id"]))
                        continue
                    changed = any(
                        (r0["partner"] or "").strip() != new_entries[p0]["partner"]
                        or (r0["role"] or "").strip() != new_entries[p0]["role"]
                        or (r0["partner_unit"] or "").strip() != new_entries[p0]["partner_unit"]
                        or (r0["partner_role"] or "").strip() != new_entries[p0]["partner_role"]
                        or (r0["team_members"] or "[]") != new_entries[p0]["team_members"]
                        or (r0["gender"] or "").strip() != new_entries[p0]["gender"]
                        or (r0["unit_self"] or "").strip() != new_entries[p0]["unit_self"]
                        for p0 in old_projs)
                    # 就地更新与原样保留的项目都记入 surviving（=已有旧行承接、不再新插），
                    # 否则插入循环会对变更项目再插一行，破坏「同项目只一行=最新状态」。
                    surviving.update(old_projs)
                    if changed:
                        e0 = new_entries[old_projs[0]]
                        conn.execute(
                            "UPDATE registrations SET partner=?, role=?, partner_unit=?, partner_role=?, "
                            "team_members=?, gender=?, unit_self=?, status='pending', "
                            "review_note=COALESCE(review_note,'')||?, reviewed_at=datetime('now','localtime') "
                            "WHERE id=?",
                            (e0["partner"], e0["role"], e0["partner_unit"], e0["partner_role"],
                             e0["team_members"], e0["gender"], e0["unit_self"],
                             "｜覆盖更新：条目变更，重新审核", r0["id"]))
                        n_changed += 1
                    else:
                        n_kept += 1
            if merged_codes:
                submit_code = merged_codes[0]
                n_new = len([p0 for p0 in projs if p0 not in surviving])
                if not n_changed and not n_new:
                    problems.append("已覆盖更新此前报名——所有项目均未变更，保持原审核状态")
                else:
                    problems.append("已覆盖更新此前报名——变更 %d 项（重新审核）、新增 %d 项；未变更 %d 项保持原审核状态"
                                    % (n_changed, n_new, n_kept))
                kept_any = True
                kept_total += n_kept + n_changed
        for proj in projs:
            if mode == "individual" and proj in surviving:
                continue   # R173c 未变更且已通过/已编入：原行保留，不插重复行
            partner_val = partners.get(proj, str(m.get("partner") or "").strip())
            if proj_pform.get(proj) != "double":
                partner_val = ""   # R173g 单人/集体项目不落舞伴
            pg_val = str(m.get("partner_gender") or "").strip()
            if pg_val not in ("男", "女"):
                pg_val = ""
            conn.execute(
                "INSERT INTO registrations(competition_id, mode, batch_id, unit, contact_name, contact_phone, "
                "name, gender, unit_self, role, partner, partner_gender, partner_unit, partner_role, partners, projects, note, submit_code, team_members) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (competition_id, mode, batch_id,
                 unit or str(m.get("unit") or "").strip(),
                 name if mode == "individual" else contact_name,
                 phone if mode == "individual" else contact_phone,
                 name, gender, str(m.get("unit") or "").strip(),
                 str(m.get("role") or "").strip()[:20],
                 partner_val,
                 pg_val if proj_pform.get(proj) == "double" else "",
                 str(m.get("partner_unit") or "").strip(),
                 str(m.get("partner_role") or "").strip()[:20],
                 "", proj, note, submit_code,
                 json.dumps([str(x).strip() for x in (m.get("team_members") or []) if str(x).strip()], ensure_ascii=False)))
            ins += 1
        if mode != "individual":
            new_ins += 1
    if ins == 0 and not (mode == "individual" and kept_any):
        conn.rollback()
        raise HTTPException(status_code=400, detail="；".join(problems[:3]) or "无有效报名条目")
    conn.commit()
    # R148：无新入库（全部合并进已有报名）时返回旧码——新码未落库，返回即幽灵码；
    # 混合场景（新入库+合并）以新批码为准，并在 problems 里告知合并条目的归属码。
    final_code = merged_codes[0] if merged_codes else submit_code
    # R173c 审计计数含保留/就地更新行——全未变更的覆盖提交也如实记录条目数（而非 0）
    _audit("报名提交", "register_submit", "comp:{0}".format(competition_id),
           "{0} 模式 {1} 条（提交码 {2}）".format(mode, ins + kept_total, final_code), _client_ip(request))
    # R152 跨提交码查重警告：同一选手/同一搭档组合已在他处报名（其他手机号/其他单位/
    # 互报）——不阻断提交（是否重复由管理员裁决），但让提交者当场知情。
    warnings = []
    # R173c 提交侧名单同步：覆盖放弃的项目即时从名单移除（不再等编入触发；
    # 全部条目未变更、无新编入时这是唯一同步时机）。已编排场次的不动，转警告。
    if mode == "individual" and kept_any:
        try:
            synced = []
            for m0 in sorted({str(mm.get("name") or "").strip() for mm in members if str(mm.get("name") or "").strip()}):
                synced.extend(_sync_roster_drops(conn, competition_id, m0))
            if synced:
                conn.commit()
            for s0 in synced:
                warnings.append(s0["reason"])
        except Exception:
            conn.rollback()
    # R154 双人项目搭档提醒：勾选了双人项目但未填舞伴 → 当场提示
    pform_by_code = {p["code"]: p.get("pform") for p in _reg_proj_list(conn, competition_id)}
    for m in members:
        has_double = any(pform_by_code.get(x) == "double" for x in (m.get("projects") or []))
        if has_double and not str(m.get("partner") or "").strip():
            warnings.append("%s 报名了双人项目但未填舞伴姓名——双人项目以男伴背号编入，请补填舞伴" %
                            (str(m.get("name") or "该选手")))
    # R158 团体分归属提醒：个人报名未填单位 → 该选手名次无法计入团体总分榜（当场知情，管理员可补录）。
    # R173 单位不收集（ind_fields.unit=hidden）的赛事不提示——单位本就不是该赛事的选手属性。
    if mode == "individual" and st["ind_fields"]["unit"] != "hidden":
        no_unit = [str(m.get("name") or "").strip() or "（未填姓名）" for m in members
                   if not str(m.get("unit") or "").strip()]
        if no_unit:
            warnings.append("未填单位：%s——其名次将无法计入团体总分榜；如需计分请填写单位" %
                            "、".join(no_unit))
    # R159 队列舞提醒：集体项目未填队员名单 → 证书需要事后手动录入成员
    for m in members:
        is_group = any(pform_by_code.get(x) == "group" for x in (m.get("projects") or []))
        tm = [str(x).strip() for x in (m.get("team_members") or []) if str(x).strip()]
        if is_group and not tm:
            warnings.append("集体/队列舞项目未填队员名单——证书生成时需要事后手动录入成员，建议补填")
    touched = [r["id"] for r in db.rows(conn.execute(
        "SELECT id FROM registrations WHERE competition_id=? AND submit_code=?",
        (competition_id, final_code)))] + merged_ids
    if touched:
        cmap = _reg_conflicts(conn, competition_id)
        for rid in touched:
            c = cmap.get(str(rid))
            if not c:
                continue
            for typ in c["types"]:
                msg = {"dup_pair": "该搭档组合被重复报名（同账号重复/同向重复）——请管理员在审核页裁决",
                       "mutual_pair": "该组合为选手与舞伴互报——编入时自动只保留一对背号（无需处理）",
                       "dup_person": "该选手姓名已有其他报名条目",
                       "unit_conflict": "该选手被报在不同单位（一人只能属于一个单位）",
                       "imported_conflict": "该选手同项目已在正式名单中"}.get(typ, typ)
                if msg not in warnings:
                    warnings.append(msg)
    return {"ok": True, "count": ins + kept_total, "submit_code": final_code,
            "merged": len(merged_codes), "problems": problems, "warnings": warnings}


# ---------------- R142 设项（项目编号=自然数，筹备期在「设项与报名」维护） ----------------
@app.post("/api/events/{competition_id}/projects")
async def api_projects_add(competition_id: int, request: Request = None):
    s = require_admin(request)
    ca = _compadmin(request)
    if ca and ca["comp_id"] != competition_id:
        raise HTTPException(status_code=403, detail="赛事管理员仅可操作自己的赛事")
    body = await request.json()
    name = str(body.get("name") or "").strip()[:60]
    if not name:
        raise HTTPException(status_code=400, detail="项目名称必填")
    conn = db.get_db()
    existing = {r["code"] for r in db.rows(conn.execute(
        "SELECT code FROM projects WHERE competition_id=?", (competition_id,)))}
    code = str(body.get("code") or "").strip()
    if not code:
        nxt = 1
        while str(nxt) in existing:
            nxt += 1
        code = str(nxt)   # R137 口径：项目编号=自然数
    if code in existing:
        raise HTTPException(status_code=400, detail="项目编号已存在: " + code)
    # R152：同名项目拒绝——报名 chips 按名称选择，同名会让选手无法分清（也不同号去重）
    dup = db.rowdict(conn.execute(
        "SELECT code FROM projects WHERE competition_id=? AND name=?", (competition_id, name)).fetchone())
    if dup:
        raise HTTPException(status_code=400, detail="同名项目已存在: %s（编号 %s）" % (name, dup["code"]))
    if not re.match(r"^[A-Za-z0-9\u4e00-\u9fff-]{1,20}$", code):
        raise HTTPException(status_code=400, detail="项目编号限 1-20 位字母/数字/汉字/连字符")
    # R153/R154 项目画像：舞种（未填按名称推断）/类别/参赛形式（必填）/说明
    dances = body.get("dances")
    if isinstance(dances, list):
        dances = ",".join(str(x).strip() for x in dances if str(x).strip())
    dances = ",".join(dict.fromkeys(x.strip() for x in str(dances or "").split(",") if x.strip()))[:200]
    if not dances:
        dances = ",".join(_infer_dances(name))
    category = str(body.get("category") or "").strip()[:30]
    pform = str(body.get("pform") or "").strip()
    if pform not in _PFORMS:
        raise HTTPException(status_code=400, detail="参赛形式必填：单人 / 双人 / 集体")
    is_group = 1 if pform == "group" else 0
    note = str(body.get("note") or "").strip()[:200]
    conn.execute("INSERT INTO projects(competition_id, code, name, dances, category, is_group, pform, note) VALUES(?,?,?,?,?,?,?,?)",
                 (competition_id, code, name, dances, category, is_group, pform, note))
    conn.commit()
    _audit(_actor_name(s), "project_add", "comp:{0}".format(competition_id),
           "{0} {1}".format(code, name), _client_ip(request))
    return {"ok": True, "code": code}


@app.delete("/api/events/{competition_id}/projects/{code}")
async def api_projects_delete(competition_id: int, code: str, request: Request = None):
    s = require_admin(request)
    ca = _compadmin(request)
    if ca and ca["comp_id"] != competition_id:
        raise HTTPException(status_code=403, detail="赛事管理员仅可操作自己的赛事")
    conn = db.get_db()
    used_reg = conn.execute("SELECT COUNT(*) c FROM registrations WHERE competition_id=? AND projects LIKE ?",
                            (competition_id, "%" + code + "%")).fetchone()["c"]
    used_comp = conn.execute("SELECT COUNT(*) c FROM competitors WHERE competition_id=? AND project_code=?",
                             (competition_id, code)).fetchone()["c"]
    used_ev = conn.execute("SELECT COUNT(*) c FROM events WHERE competition_id=? AND project_code=?",
                           (competition_id, code)).fetchone()["c"]
    if used_reg or used_comp or used_ev:
        raise HTTPException(status_code=400,
                            detail="项目已被引用（报名 {0}/名单 {1}/场次 {2}）——不能删除".format(used_reg, used_comp, used_ev))
    conn.execute("DELETE FROM projects WHERE competition_id=? AND code=?", (competition_id, code))
    conn.commit()
    _audit(_actor_name(s), "project_delete", "comp:{0}".format(competition_id), code, _client_ip(request))
    return {"ok": True}


@app.get("/api/public/events/{competition_id}/my-registrations")
async def api_my_registrations(competition_id: int, request: Request = None, name: str = "", phone: str = ""):
    """R171t 选手自助管理入口：按姓名+手机号查询本人条目（每报项条目一行，含舞伴/状态）。

    返回 found=False 即无报名（走全新新增）；found=True 时报名页载入现有条目，
    提交=全量覆盖（该选手姓名+手机号下所有条目以最新提交为准）。"""
    comp = _public_comp_or_404(competition_id, request)
    name = str(name or "").strip()
    phone = str(phone or "").strip()
    if not name or not phone:
        raise HTTPException(status_code=400, detail="请提供姓名与手机号")
    st_map = {"pending": "待审核", "approved": "已通过", "rejected": "未通过", "imported": "已编入名单"}
    pnames = _project_names(db.get_db(), competition_id)
    rows = db.rows(db.get_db().execute(
        "SELECT id, projects, partner, partners, status, review_note, created_at, gender, unit_self FROM registrations "
        "WHERE competition_id=? AND name=? AND COALESCE(contact_phone,'')=? AND mode='individual' "
        "AND status!='rejected' ORDER BY id", (competition_id, name, phone)))
    entries = []
    for r in rows:
        try:
            pmap = json.loads(r["partners"] or "{}")
        except (ValueError, TypeError):
            pmap = {}
        for code in [x for x in (r["projects"] or "").split(",") if x]:
            entries.append({"registration_id": r["id"], "project": code,
                            "project_name": pnames.get(code, code),
                            "partner": (pmap.get(code) or r["partner"] or "").strip(),
                            "status": r["status"], "status_label": st_map.get(r["status"], r["status"]),
                            "created_at": r["created_at"]})
    first = rows[0] if rows else None
    return {"found": bool(entries), "entries": entries,
            "gender": (first or {}).get("gender") or "", "unit": (first or {}).get("unit_self") or ""}


@app.get("/api/public/events/{competition_id}/register/status")
async def api_register_status(competition_id: int, request: Request = None, code: str = ""):
    """报名进度自查：凭提交码查询（提交码即凭证）。"""
    comp = _public_comp_or_404(competition_id, request)
    code = (code or "").strip().upper()
    if not code:
        raise HTTPException(status_code=400, detail="请提供提交码")
    rows = db.rows(db.get_db().execute(
        "SELECT name, unit, partner, partners, projects, status, review_note, created_at, mode FROM registrations "
        "WHERE competition_id=? AND submit_code=? ORDER BY id", (competition_id, code)))
    st_map = {"pending": "待审核", "approved": "已通过", "rejected": "未通过", "imported": "已编入名单"}
    return {"ok": bool(rows), "pnames": _project_names(db.get_db(), competition_id),   # R152：进度表项目显示名称而非编号
            "entries": [
        {"name": r["name"], "unit": r["unit"], "partner": r["partner"],
         "partners": json.loads(r["partners"] or "{}"),
         "projects": [p for p in (r["projects"] or "").split(",") if p],
         "status": r["status"], "status_label": st_map.get(r["status"], r["status"]),
         "review_note": r["review_note"], "created_at": r["created_at"]} for r in rows]}


# ---------------- R143 报名入口体系：公开二维码 + 单位管理员链接（免登录 HMAC） ----------------
def _unit_link_seed(conn, competition_id: int) -> str:
    """R148 单位链接轮换种子（app_meta）。空 = 未轮换过（兼容历史无 seed 段的链接）。"""
    key = "unit_link_seed:{0}".format(competition_id)
    row = db.rowdict(conn.execute("SELECT value FROM app_meta WHERE key=?", (key,)).fetchone())
    return row["value"] if row else ""


def _sign_unit(conn, competition_id: int, unit: str) -> str:
    """单位链接签名（含轮换 seed 段）。"""
    import hmac as _h
    key = _link_secret(conn).encode()
    msg = "{0}|unitmgr|{1}|{2}".format(competition_id, unit, _unit_link_seed(conn, competition_id)).encode()
    return _h.new(key, msg, "sha256").hexdigest()[:32]


def _unit_link(conn, competition_id: int, unit: str) -> str:
    """单位管理员直达链接：HMAC 签名（单位名+轮换种子），点开即以该单位名义填报。"""
    token = _sign_unit(conn, competition_id, unit)
    return "/competitions/{0}/unit-register/{1}/{2}".format(
        competition_id, urllib.parse.quote(unit, safe=""), token)


def _check_unit_link(conn, competition_id: int, unit: str, token: str) -> bool:
    import hmac as _h
    key = _link_secret(conn).encode()
    seed = _unit_link_seed(conn, competition_id)
    msg = "{0}|unitmgr|{1}|{2}".format(competition_id, unit, seed).encode()
    if _h.compare_digest(_h.new(key, msg, "sha256").hexdigest()[:32], token or ""):
        return True
    if not seed:
        # 未轮换过：兼容历史链接（签名不含 seed 段）；一旦轮换即全部作废
        return _check_direct(conn, competition_id, "unitmgr", unit, token)
    return False


@app.post("/api/events/{competition_id}/registrations/unit-links/rotate")
async def api_unit_links_rotate(competition_id: int, request: Request = None):
    """R148 轮换单位链接种子：此前发出的全部单位链接立即失效（防外泄后无法吊销）。
    轮换后请在「设项与报名」重新生成各单位链接并重新分发。"""
    s = require_admin(request)
    ca = _compadmin(request)
    if ca and ca["comp_id"] != competition_id:
        raise HTTPException(status_code=403, detail="赛事管理员仅可操作自己的赛事")
    _comp_or_404(competition_id)
    conn = db.get_db()
    seed = secrets.token_hex(16)
    conn.execute("INSERT OR REPLACE INTO app_meta(key, value) VALUES(?, ?)",
                 ("unit_link_seed:{0}".format(competition_id), seed))
    conn.commit()
    _audit(_actor_name(s), "unit_links_rotate", "comp:{0}".format(competition_id),
           "全部单位链接已作废重签", _client_ip(request))
    return {"ok": True}


def _reg_unit_dedup_upsert(conn, competition_id: int, unit: str, m: dict,
                           contact_name: str, contact_phone: str):
    """R143 标准入库+去重：同赛事+单位报名+同姓名+同搭档 → 更新（项目集合并、字段刷新、保留审核状态）；
    否则新入库。返回 (added, updated, problem)。"""
    name = str(m.get("name") or "").strip()
    gender = str(m.get("gender") or "").strip()
    projs = [str(x).strip() for x in (m.get("projects") or [])]
    partner = str(m.get("partner") or "").strip()
    if not name:
        return 0, 0, "存在未填写姓名的成员"
    if gender not in ("男", "女"):
        return 0, 0, "%s 性别必填（男/女）" % name
    if not projs:
        return 0, 0, "%s 未选择项目" % name
    proj_codes = {r["code"] for r in db.rows(conn.execute(
        "SELECT code FROM projects WHERE competition_id=?", (competition_id,)))}
    bad = [x for x in projs if x not in proj_codes]
    if bad:
        return 0, 0, "%s 项目无效: %s" % (name, ",".join(bad[:3]))
    existing = db.rowdict(conn.execute(
        "SELECT id, projects FROM registrations WHERE competition_id=? AND mode='unit' AND unit=? "
        "AND name=? AND COALESCE(partner,'')=? ORDER BY id LIMIT 1",
        (competition_id, unit, name, partner)).fetchone())
    if existing:
        merged = list(dict.fromkeys(
            [p for p in (existing["projects"] or "").split(",") if p] + projs))
        conn.execute("UPDATE registrations SET gender=?, role=?, partner_unit=?, partner_role=?, projects=?, "
                     "contact_name=?, contact_phone=? WHERE id=?",
                     (gender, str(m.get("role") or "").strip()[:20],
                      str(m.get("partner_unit") or "").strip(), str(m.get("partner_role") or "").strip()[:20],
                      ",".join(merged), contact_name, contact_phone, existing["id"]))
        return 0, 1, ""
    batch_id = secrets.token_hex(8)
    sc = "BM" + secrets.token_hex(3).upper()
    conn.execute(
        "INSERT INTO registrations(competition_id, mode, batch_id, unit, contact_name, contact_phone, "
        "name, gender, role, partner, partner_unit, partner_role, projects, submit_code) "
        "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (competition_id, "unit", batch_id, unit, contact_name, contact_phone,
         name, gender, str(m.get("role") or "").strip()[:20], partner,
         str(m.get("partner_unit") or "").strip(), str(m.get("partner_role") or "").strip()[:20],
         ",".join(projs), sc))
    return 1, 0, ""


@app.get("/api/events/{competition_id}/registrations/entry-links")
async def api_reg_entry_links(competition_id: int, request: Request = None):
    """R143 报名入口：公开页链接+二维码（data URI PNG）+ 单位管理员链接列表。"""
    require_admin(request)
    comp = _comp_or_404(competition_id)
    conn = db.get_db()
    pub = "/competitions/{0}/register".format(competition_id)
    try:
        import segno
        buf0 = io.BytesIO()
        segno.make(_abs_url(request, pub), error="m").save(buf0, kind="png", scale=6, border=2)
        qr = "data:image/png;base64," + base64.b64encode(buf0.getvalue()).decode()
    except ImportError:
        qr = ""
    units = []
    for r in db.rows(conn.execute(
            "SELECT DISTINCT unit FROM registrations WHERE competition_id=? AND mode='unit' AND unit!='' ORDER BY unit",
            (competition_id,))):
        u = r["unit"]
        units.append({"unit": u,
                      "url": _abs_url(request, _unit_link(conn, competition_id, u)),
                      "count": conn.execute("SELECT COUNT(*) c FROM registrations WHERE competition_id=? AND unit=?",
                                            (competition_id, u)).fetchone()["c"]})
    return {"public_url": _abs_url(request, pub), "public_qr": qr, "unit_links": units}


@app.post("/api/events/{competition_id}/registrations/unit-links")
async def api_reg_unit_link_create(competition_id: int, request: Request = None):
    """为指定单位生成管理员链接（无需该单位已提交过报名）。"""
    require_admin(request)
    body = await request.json()
    unit = str(body.get("unit") or "").strip()[:60]
    if not unit:
        raise HTTPException(status_code=400, detail="单位名称必填")
    conn = db.get_db()
    return {"ok": True, "unit": unit, "url": _abs_url(request, _unit_link(conn, competition_id, unit))}


@app.get("/competitions/{competition_id}/unit-register/{unit}/{token}", response_class=HTMLResponse)
async def unit_register_page(request: Request, competition_id: int, unit: str, token: str):
    """R143 单位管理员报名页（免登录，HMAC 校验）：以该单位名义直接添加报项或上传报项 CSV。"""
    conn = db.get_db()
    comp = _public_comp_or_404(competition_id, request)
    if not comp or not _check_unit_link(conn, competition_id, unit, token):
        raise HTTPException(status_code=403, detail="单位报名链接无效（赛事未开放或链接已失效）")
    st = _reg_settings(comp)
    closed = not (st["open"] and "unit" in st["modes"])
    entries, contact = [], {"contact_name": "", "contact_phone": ""}
    if not closed:
        entries = [dict(e) for e in db.rows(conn.execute(
            "SELECT id, name, gender, role, partner, partner_unit, partner_role, projects, status, review_note "
            "FROM registrations WHERE competition_id=? AND unit=? AND mode='unit' ORDER BY id", (competition_id, unit)))]
        c0 = db.rowdict(conn.execute(
            "SELECT contact_name, contact_phone FROM registrations WHERE competition_id=? AND unit=? AND mode='unit' "
            "ORDER BY id DESC LIMIT 1", (competition_id, unit)).fetchone())
        if c0:
            contact = {"contact_name": c0["contact_name"] or "", "contact_phone": c0["contact_phone"] or ""}
    return templates.TemplateResponse(request, "unit_register.html", {
        "request": request, "comp": comp, "unit": unit, "token": token,
        "projects": [] if closed else _reg_proj_list(conn, competition_id),
        "closed": closed, "entries": entries, "contact": contact})


@app.post("/api/public/events/{competition_id}/unit-register/{unit}/{token}")
async def api_unit_register_submit(competition_id: int, unit: str, token: str, request: Request = None):
    """单位管理员提交报项：{contact_name, contact_phone, members:[{name,gender,role,partner,…,projects}]}。
    去重：同赛事+单位报名+同姓名+同搭档已存在 → 项目集合并/字段刷新（保留审核状态）。"""
    conn = db.get_db()
    comp = _public_comp_or_404(competition_id, request)
    if not comp or not _check_unit_link(conn, competition_id, unit, token):
        raise HTTPException(status_code=403, detail="单位报名链接无效")
    st = _reg_settings(comp)
    if not st["open"] or "unit" not in st["modes"]:
        raise HTTPException(status_code=400, detail="报名未开放")
    body = await request.json()
    contact_name = str(body.get("contact_name") or "").strip()
    contact_phone = str(body.get("contact_phone") or "").strip()
    if not contact_name or not contact_phone:
        raise HTTPException(status_code=400, detail="请填写联系人与联系电话")
    members = body.get("members") or []
    if not isinstance(members, list) or not members:
        raise HTTPException(status_code=400, detail="缺少报项成员")
    added, updated, problems = 0, 0, []
    for m in members:
        a, u0, problem = _reg_unit_dedup_upsert(conn, competition_id, unit, m, contact_name, contact_phone)
        added += a; updated += u0
        if problem:
            problems.append(problem)
    if added == 0 and updated == 0 and problems:
        conn.rollback()
        raise HTTPException(status_code=400, detail="；".join(problems[:3]))
    conn.commit()
    _audit("单位管理员（%s）" % unit, "unit_register", "comp:{0}".format(competition_id),
           "新增 {0} 更新 {1}".format(added, updated), _client_ip(request))
    sse.bus.publish(competition_id, "schedule_changed",
                    {"unit_register": {"unit": unit, "added": added, "updated": updated}})
    return {"ok": True, "added": added, "updated": updated, "problems": problems}


@app.get("/api/public/events/{competition_id}/unit-register-template")
async def api_unit_register_template(competition_id: int, request: Request = None):
    """R153 单位报名导入模板：统一格式 + 首行示例（用真实项目编号，导入时自动跳过示例行）。"""
    comp = _public_comp_or_404(competition_id, request)
    projs = _reg_proj_list(db.get_db(), competition_id)
    example_codes = "/".join(p["code"] for p in projs[:2]) or "1"
    lines = [
        "姓名,性别,身份,搭档姓名,项目编号",
        "【示例】张三,男,新生,,%s" % example_codes,
        "（上面示例行仅供对照——填真实队员时请删除或覆盖；多个项目编号用 / 分隔）",
    ]
    return Response("\n".join(lines).encode("utf-8-sig"), media_type="text/csv",
                    headers={"Content-Disposition": "attachment; filename=unit-register-template.csv"})


@app.post("/api/public/events/{competition_id}/unit-register/{unit}/{token}/import")
async def api_unit_register_import(competition_id: int, unit: str, token: str, request: Request = None):
    """单位管理员上传报项 CSV：列（姓名,性别,身份,搭档姓名,搭档单位,搭档身份,项目编号…）。
    项目编号列头写项目编号（如 1、2），行内该列填 1 即报该项目。"""
    conn = db.get_db()
    comp = _public_comp_or_404(competition_id, request)
    if not comp or not _check_unit_link(conn, competition_id, unit, token):
        raise HTTPException(status_code=403, detail="单位报名链接无效")
    st = _reg_settings(comp)
    if not st["open"] or "unit" not in st["modes"]:
        raise HTTPException(status_code=400, detail="报名未开放")
    raw = await request.body()
    header, data_rows = _read_csv_body(raw)
    h = {name.strip(): i for i, name in enumerate(header)}
    for c0 in ("姓名", "性别"):
        if c0 not in h:
            raise HTTPException(status_code=400, detail="缺少列: " + c0)
    fixed = ("姓名", "性别", "身份", "搭档姓名", "搭档单位", "搭档身份")
    code_list = {p["code"] for p in _reg_proj_list(conn, competition_id)}
    if "项目编号" in h:
        # R153 统一模板格式：项目编号列，多项目用 / 分隔
        members, problems = [], []
        for r in data_rows:
            def get(c0):
                return (r[h[c0]].strip() if h.get(c0) is not None and h[c0] < len(r) else "")
            name = get("姓名")
            if not name or name.startswith("（上面示例行") or name.startswith("【示例】"):
                continue
            raw = get("项目编号").replace("／", "/").replace("、", "/").replace(",", "/")
            projs = [x.strip() for x in raw.split("/") if x.strip()]
            bad = [x for x in projs if x not in code_list]
            if bad:
                problems.append("%s 项目编号无效: %s（可用：%s）" % (name, ",".join(bad[:3]), ",".join(sorted(code_list))))
                continue
            members.append({"name": name, "gender": get("性别"), "role": get("身份"),
                            "partner": get("搭档姓名"), "partner_unit": get("搭档单位"),
                            "partner_role": get("搭档身份"), "projects": projs})
    else:
        # 旧格式：每项目一列，行内标记 1
        proj_cols = [c0 for c0 in h if c0 not in fixed]
        members, problems = [], []
        for r in data_rows:
            def get(c0):
                return (r[h[c0]].strip() if h.get(c0) is not None and h[c0] < len(r) else "")
            name = get("姓名")
            if not name:
                continue
            projs = [c0 for c0 in proj_cols if get(c0)]
            members.append({"name": name, "gender": get("性别"), "role": get("身份"),
                            "partner": get("搭档姓名"), "partner_unit": get("搭档单位"),
                            "partner_role": get("搭档身份"), "projects": projs})
    contact_row = db.rowdict(conn.execute(
        "SELECT contact_name, contact_phone FROM registrations WHERE competition_id=? AND unit=? AND mode='unit' "
        "ORDER BY id DESC LIMIT 1", (competition_id, unit)).fetchone())
    contact_name = (contact_row or {}).get("contact_name") or (unit + "管理员")
    contact_phone = (contact_row or {}).get("contact_phone") or "—"
    added, updated = 0, 0
    for m in members:
        a, u0, problem = _reg_unit_dedup_upsert(conn, competition_id, unit, m, contact_name, contact_phone)
        added += a; updated += u0
        if problem:
            problems.append(problem)
    conn.commit()
    _audit("单位管理员（%s）" % unit, "unit_register_import", "comp:{0}".format(competition_id),
           "CSV 新增 {0} 更新 {1}".format(added, updated), _client_ip(request))
    sse.bus.publish(competition_id, "schedule_changed",
                    {"unit_register": {"unit": unit, "added": added, "updated": updated}})
    return {"ok": True, "added": added, "updated": updated, "problems": problems[:10], "total": len(members)}


@app.get("/events/{competition_id}/registrations", response_class=HTMLResponse)
async def registrations_page(request: Request, competition_id: int):
    """R173d 报名管理（③ 报名子页：设置/入口/明细/编入）。设项与审核拆为独立子页。"""
    require_admin(request)
    comp = _comp_or_404(competition_id)
    return templates.TemplateResponse(request, "registrations.html",
                                      {"request": request, "comp": comp, "tab": "reg"})


@app.get("/events/{competition_id}/registrations/setup", response_class=HTMLResponse)
async def registrations_setup_page(request: Request, competition_id: int):
    """R173d 设项子页：批量生成 / 单个添加 / 项目画像与报名数。"""
    require_admin(request)
    comp = _comp_or_404(competition_id)
    return templates.TemplateResponse(request, "reg_setup.html",
                                      {"request": request, "comp": comp, "tab": "setup"})


@app.get("/events/{competition_id}/registrations/review", response_class=HTMLResponse)
async def registrations_review_page(request: Request, competition_id: int):
    """R173d 审核子页：按项目分组的全部报名名单 + 逐条/整项审核动作。"""
    require_admin(request)
    comp = _comp_or_404(competition_id)
    return templates.TemplateResponse(request, "reg_review.html",
                                      {"request": request, "comp": comp, "tab": "review"})


def _reg_norm(name):
    """R152 报名查重的姓名归一：去空格/全角空格。"""
    return re.sub(r"[\s\u3000]+", "", str(name or ""))


def _reg_conflicts(conn, competition_id):
    """R152 报名冲突扫描（管理员确认与编入去重的单一来源）。

    口径：
    - 重复搭档（dup_pair）：两条报名的无序 {选手, 搭档} 组合相同且项目有交集
      ——典型场景是选手与舞伴各自用链接互报（跨提交码/跨单位）。
    - 同名多报（dup_person）：同一选手姓名作为「选手」出现在 2+ 条报名（同联系方式
      的重复在提交时已合并；这里抓的是跨手机号/跨单位/跨模式）。
    - 单位冲突（unit_conflict）：同一选手姓名在多条报名中归属不同单位
      ——一人只能属于一个单位，编入时以最早条目为准并报告。
    - 已在名单（imported_conflict）：待审/已通过条目的选手+项目已在正式名单中。
    返回 {str(reg_id): {"types": [...], "related": [相关条目 id], "note": "…"}}，
    只含存在冲突的条目；rejected 不参与判定。"""
    rows = db.rows(conn.execute(
        "SELECT * FROM registrations WHERE competition_id=? AND status!='rejected' ORDER BY id",
        (competition_id,)))
    imported = db.rows(conn.execute(
        "SELECT number, name, project_code FROM competitors WHERE competition_id=?", (competition_id,)))
    out = {}
    rows = [dict(r) for r in rows]   # R152：一次性落 dict + 计算字段，供全部判定循环复用
    by_person = {}
    by_pair = {}
    for r in rows:
        r["_norm"] = _reg_norm(r["name"])
        r["_partner_norm"] = _reg_norm(r["partner"])
        r["_projs"] = {p for p in (r["projects"] or "").split(",") if p}
        r["_unit"] = (r["unit"] or r["unit_self"] or "").strip()
        by_person.setdefault(r["_norm"], []).append(r)
        if r["_partner_norm"]:
            by_pair.setdefault(frozenset((r["_norm"], r["_partner_norm"])), []).append(r)

    def flag(rid, ctype, note, related):
        d = out.setdefault(str(rid), {"types": [], "related": [], "note": ""})
        if ctype not in d["types"]:
            d["types"].append(ctype)
        for x in related:
            if x not in d["related"]:
                d["related"].append(x)
        d["note"] = note

    # 重复搭档（R173e 互报甄别：不同手机号且互为搭档 = 正常互报，编入时自动去重，
    # 标 informational 的 mutual_pair——此前一律标 dup_pair 警告，审核页满屏冲突
    # 让正常互报看起来像未处理问题；同账号重复/同向重复才是真冲突，保持 dup_pair）
    for key, lst in by_pair.items():
        if len(lst) < 2:
            continue
        for i, a in enumerate(lst):
            others = [b for j, b in enumerate(lst) if j != i]
            overlap = [b for b in others if a["_projs"] & b["_projs"]]
            for b in overlap:
                # 互报 = 两个不同姓名互为搭档（镜像）；同姓名行（同名不同手机号再报一次）
                # 是同向重复，标 dup_pair 交管理员裁决（dup_person 也会同时命中）
                reciprocal = a["partner"] == b["name"] and b["partner"] == a["name"] \
                    and _reg_norm(a["name"]) != _reg_norm(b["name"])
                if reciprocal:
                    flag(a["id"], "mutual_pair",
                         "互报（与 %s）——编入时自动只保留一对背号" % b["name"], [b["id"]])
                else:
                    flag(a["id"], "dup_pair",
                         "同一搭档组合重复报名（与 %s）" % "、".join("#%d %s" % (x["id"], x["submit_code"] or "?") for x in overlap),
                         [x["id"] for x in overlap])
    # 同名多报 + 单位冲突
    # R173 同名但不同身份（模式/联系手机）才构成「多报」——一项目一行模型下同一次
    # 提交天然多行（姓名+手机号=同一选手），自报 dup_person 会让每次提交恒带警告。
    def _ident(r0):
        return (r0.get("mode") or "", (r0.get("contact_phone") or "").strip())
    for name, lst in by_person.items():
        if len({_ident(b) for b in lst}) > 1:
            for a in lst:
                others = [b for b in lst if b["id"] != a["id"] and _ident(b) != _ident(a)]
                if not others:
                    continue
                flag(a["id"], "dup_person",
                     "同名选手有多条报名（%s）" % "、".join(
                         "#%d(%s)" % (b["id"], (b.get("contact_phone") or "").strip()[-4:] or b["unit"] or b["unit_self"] or "?")
                         for b in others[:3]),
                     [b["id"] for b in others])
        units = {b["_unit"] for b in lst if b["_unit"]}
        if len(units) > 1:
            for a in lst:
                flag(a["id"], "unit_conflict",
                     "同一选手被报在不同单位：%s（编入以最早条目为准）" % "、".join(sorted(units)),
                     [b["id"] for b in lst if b["id"] != a["id"]])
    # 已在名单
    for r in rows:
        if r["status"] == "imported":
            continue
        hit = [c for c in imported if _reg_norm(c["name"]) == r["_norm"] and c["project_code"] in r["_projs"]]
        if hit:
            flag(r["id"], "imported_conflict",
                 "该选手 %s 项目已在正式名单中（背号 %s）" % ("、".join(sorted(c["project_code"] for c in hit)), hit[0]["number"]),
                 [])
    return out


@app.get("/api/events/{competition_id}/registrations")
async def api_registrations_list(competition_id: int, request: Request = None):
    require_admin(request)
    comp = _comp_or_404(competition_id)
    conn = db.get_db()
    rows = db.rows(conn.execute(
        "SELECT * FROM registrations WHERE competition_id=? ORDER BY (status!='pending'), status, id DESC",
        (competition_id,)))
    pnames = _project_names(conn, competition_id)
    st = _reg_settings(comp)
    # R174d 各项目报名统计以去重后的组合数为准：双人项目互报两条 = 一个参赛组合，
    # 只计 1；单人/集体按人（队伍）去重；驳回行不计（非有效报名）。
    pform_map = {p0["code"]: p0.get("pform") for p0 in _reg_proj_list(conn, competition_id)}
    stats = {}
    seen = set()
    for r in rows:
        if r["status"] == "rejected":
            continue
        for p in (r["projects"] or "").split(","):
            if not p:
                continue
            if pform_map.get(p) == "double" and (r["partner"] or "").strip():
                key = (p, tuple(sorted([_reg_norm(r["name"]), _reg_norm(r["partner"])])))
            else:
                key = (p, _reg_norm(r["name"]))
            if key in seen:
                continue
            seen.add(key)
            stats[p] = stats.get(p, 0) + 1
    return {"settings": st, "reg_note": st["note"],
            "reg_open": st["open"], "reg_modes": comp.get("reg_modes") or "individual",
            "reg_unit_code_set": bool(comp.get("reg_unit_code")),
            "projects": _reg_proj_list(conn, competition_id),
            "pnames": pnames, "stats": stats,
            "conflicts": _reg_conflicts(conn, competition_id),
            "rows": [dict(r) for r in rows]}


@app.post("/api/events/{competition_id}/registrations/settings")
async def api_registrations_settings(competition_id: int, request: Request = None):
    s = require_admin(request)
    comp = _comp_or_404(competition_id)
    ca = _compadmin(request)
    if ca and ca["comp_id"] != competition_id:
        raise HTTPException(status_code=403, detail="赛事管理员仅可操作自己的赛事")
    body = await request.json()
    modes = [m for m in (body.get("reg_modes") or []) if m in ("individual", "unit")]
    conn = db.get_db()
    max_projects = body.get("max_projects")
    max_unit_entries = body.get("max_unit_entries")
    # R172 个人报名选手字段配置：姓名/电话恒必填（定位键），性别/单位可调 required|optional|hidden
    ind_fields = {"gender": "required", "unit": "optional"}
    for k in ("gender", "unit"):
        v = str((body.get("ind_fields") or {}).get(k) or "").strip()
        if v in ("required", "optional", "hidden"):
            ind_fields[k] = v
    conn.execute(
        "UPDATE competitions SET reg_open=?, reg_modes=?, reg_note=?, reg_unit_code=?, "
        "reg_max_projects=?, reg_max_unit_entries=?, reg_ind_fields=? WHERE id=?",
        (1 if body.get("reg_open") else 0, ",".join(modes) or "individual",
         str(body.get("reg_note") or "")[:500], str(body.get("reg_unit_code") or "").strip(),
         max(0, int(max_projects)) if str(max_projects or "").isdigit() else 0,
         max(0, int(max_unit_entries)) if str(max_unit_entries or "").isdigit() else 0,
         json.dumps(ind_fields, ensure_ascii=False), competition_id))
    conn.commit()
    _audit(_actor_name(s), "reg_settings", "comp:{0}".format(competition_id),
           "开放={0} 模式={1} 每人限报={2} 单位限报={3} 字段={4}".format(
               bool(body.get("reg_open")), ",".join(modes),
               max_projects or 0, max_unit_entries or 0,
               "性别%s/单位%s" % (ind_fields["gender"], ind_fields["unit"])), _client_ip(request))
    return {"ok": True}


@app.post("/api/events/{competition_id}/registrations/{reg_id}/update")
async def api_registration_update(competition_id: int, reg_id: int, request: Request = None):
    """R173f 管理员修正报名基础信息（性别/单位/身份/舞伴单位/舞伴身份）。

    场景：性别必填启用前的存量条目缺性别，总表双人排序（男前女后）需要管理员
    就地补录。只改资料，不动审核状态；全部变更写审计。"""
    s = require_admin(request)
    ca = _compadmin(request)
    if ca and ca["comp_id"] != competition_id:
        raise HTTPException(status_code=403, detail="赛事管理员仅可操作自己的赛事")
    body = await request.json()
    conn = db.get_db()
    row = db.rowdict(conn.execute(
        "SELECT id, name FROM registrations WHERE competition_id=? AND id=?",
        (competition_id, reg_id)).fetchone())
    if not row:
        raise HTTPException(status_code=404, detail="报名条目不存在")
    # R173i 同步口径：一项目一行模型下同一选手有多条目——
    # - 本人字段（性别/单位/身份）同步到该选手全部条目（individual=同手机号；unit=同单位）；
    # - 舞伴字段（舞伴性别/舞伴单位/舞伴身份）只同步到「同舞伴」的条目（舞伴按项目可能不同）
    src = db.rowdict(conn.execute(
        "SELECT mode, name, contact_phone, unit, partner FROM registrations WHERE competition_id=? AND id=?",
        (competition_id, reg_id)).fetchone())
    person_sets, person_vals = [], []   # 本人字段 → 同步全部条目
    partner_sets, partner_vals = [], []  # 舞伴字段 → 仅同步同舞伴条目
    labels = []
    if "gender" in body:
        v = str(body["gender"] or "").strip()
        if v not in ("男", "女", ""):
            raise HTTPException(status_code=400, detail="性别须为 男/女")
        person_sets.append("gender=?"); person_vals.append(v); labels.append("性别=%s" % (v or "未填"))
    if "unit_self" in body:
        v = str(body["unit_self"] or "").strip()[:20]
        person_sets.append("unit_self=?"); person_vals.append(v); labels.append("单位=%s" % (v or "清空"))
    if "role" in body:
        v = str(body["role"] or "").strip()[:20]
        person_sets.append("role=?"); person_vals.append(v); labels.append("身份=%s" % (v or "清空"))
    if "partner_gender" in body:
        v = str(body["partner_gender"] or "").strip()
        if v not in ("男", "女", ""):
            raise HTTPException(status_code=400, detail="舞伴性别须为 男/女")
        partner_sets.append("partner_gender=?"); partner_vals.append(v); labels.append("舞伴性别=%s" % (v or "未填"))
    if "partner_unit" in body:
        v = str(body["partner_unit"] or "").strip()[:20]
        partner_sets.append("partner_unit=?"); partner_vals.append(v); labels.append("舞伴单位=%s" % (v or "清空"))
    if "partner_role" in body:
        v = str(body["partner_role"] or "").strip()[:20]
        partner_sets.append("partner_role=?"); partner_vals.append(v); labels.append("舞伴身份=%s" % (v or "清空"))
    if not person_sets and not partner_sets:
        raise HTTPException(status_code=400, detail="没有要修改的字段")
    if src["mode"] == "unit":
        cond0 = "competition_id=? AND mode='unit' AND name=? AND unit=?"
        cvals = [competition_id, src["name"], src["unit"] or ""]
    else:
        cond0 = "competition_id=? AND mode='individual' AND name=? AND COALESCE(contact_phone,'')=?"
        cvals = [competition_id, src["name"], src["contact_phone"] or ""]
    synced = 0
    if person_sets:
        conn.execute("UPDATE registrations SET " + ",".join(person_sets) + " WHERE " + cond0,
                     person_vals + cvals)
        synced = conn.execute("SELECT changes()").fetchone()[0]
    if partner_sets:
        conn.execute("UPDATE registrations SET " + ",".join(partner_sets) +
                     " WHERE " + cond0 + " AND COALESCE(partner,'')=?",
                     partner_vals + cvals + [src["partner"] or ""])
        synced = max(synced, conn.execute("SELECT changes()").fetchone()[0])
    conn.commit()
    _audit(_actor_name(s), "reg_edit", "comp:{0}:reg:{1}".format(competition_id, reg_id),
           "{0}（#{1}）：{2}｜同步条目 {3} 条".format(row["name"], reg_id, "；".join(labels), synced), _client_ip(request))
    return {"ok": True, "updated": len(person_sets) + len(partner_sets), "synced": synced}


@app.post("/api/events/{competition_id}/registrations/add")
async def api_registration_add(competition_id: int, request: Request = None):
    """R174c 管理员代报 / 现场补录：审核页直接新增报名条目。

    状态直接=已通过（管理员录入即视为有效），随后自动编入同步参赛名单；
    一项目一行落库；双人项目可带舞伴（舞伴性别选填）。全程审计。"""
    s = require_admin(request)
    ca = _compadmin(request)
    if ca and ca["comp_id"] != competition_id:
        raise HTTPException(status_code=403, detail="赛事管理员仅可操作自己的赛事")
    body = await request.json()
    name = str(body.get("name") or "").strip()
    gender = str(body.get("gender") or "").strip()
    phone = str(body.get("phone") or "").strip()
    partner = str(body.get("partner") or "").strip()
    partner_gender = str(body.get("partner_gender") or "").strip()
    projects = []
    for x in (body.get("projects") or []):
        x0 = str(x).strip()
        if x0 and x0 not in projects:
            projects.append(x0)
    if not name:
        raise HTTPException(status_code=400, detail="请填写选手姓名")
    if gender not in ("男", "女"):
        raise HTTPException(status_code=400, detail="性别必填（男/女）")
    if partner_gender and partner_gender not in ("男", "女"):
        raise HTTPException(status_code=400, detail="舞伴性别须为 男/女")
    conn = db.get_db()
    proj_codes = {r["code"] for r in db.rows(conn.execute(
        "SELECT code FROM projects WHERE competition_id=?", (competition_id,)))}
    bad = [x for x in projects if x not in proj_codes]
    if bad:
        raise HTTPException(status_code=400, detail="项目无效: %s" % ",".join(bad[:3]))
    if not projects:
        raise HTTPException(status_code=400, detail="请选择报项")
    proj_pform = {p0["code"]: p0.get("pform") for p0 in _reg_proj_list(conn, competition_id)}
    doubles = [x for x in projects if proj_pform.get(x) == "double"]
    if doubles and not partner:
        raise HTTPException(status_code=400, detail="双人项目需填写舞伴姓名")
    batch_id = secrets.token_hex(8)
    submit_code = "BM" + secrets.token_hex(3).upper()
    created = []
    for proj in projects:
        partner_val = partner if proj_pform.get(proj) == "double" else ""
        cur = conn.execute(
            "INSERT INTO registrations(competition_id, mode, batch_id, name, gender, "
            "contact_name, contact_phone, partner, partner_gender, projects, submit_code, status, note) "
            "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (competition_id, "individual", batch_id, name, gender,
             name, phone, partner_val, partner_gender if partner_val else "", proj, submit_code,
             "approved", "管理员新增"))
        created.append(cur.lastrowid)
    conn.commit()
    _audit(_actor_name(s), "reg_add", "comp:{0}".format(competition_id),
           "{0}（{1}）项目 {2}，舞伴 {3}".format(name, gender, "、".join(projects), partner or "无"),
           _client_ip(request))
    # 自动编入同步名单（只编本次新增条目；遗留 approved 由名单页提示条处理）
    want = ",".join("?" * len(created))
    arows = db.rows(conn.execute(
        "SELECT * FROM registrations WHERE competition_id=? AND status='approved' "
        "AND id IN ({0}) ORDER BY id".format(want),
        tuple([competition_id] + created)))
    conv = None
    if arows:
        conv = _convert_registrations_core(conn, competition_id, arows)
        conn.commit()
        _audit(_actor_name(s), "reg_auto_convert", "comp:{0}".format(competition_id),
               "编入 {0} 条（{1} 人 {2} 行名单）".format(conv["entries"], conv["persons"], conv["rows"]),
               _client_ip(request))
    return {"ok": True, "ids": created, "submit_code": submit_code, "convert": conv}


@app.post("/api/events/{competition_id}/registrations/{reg_id}/delete")
async def api_registration_delete(competition_id: int, reg_id: int, request: Request = None):
    """R174c 管理员删除报名条目（硬删，区别于驳回留痕）。已编入条目联动移除名单行
    （已编排场次时拒绝，提示走退赛流程）。全程审计。"""
    s = require_admin(request)
    ca = _compadmin(request)
    if ca and ca["comp_id"] != competition_id:
        raise HTTPException(status_code=403, detail="赛事管理员仅可操作自己的赛事")
    conn = db.get_db()
    row = db.rowdict(conn.execute(
        "SELECT * FROM registrations WHERE competition_id=? AND id=?",
        (competition_id, reg_id)).fetchone())
    if not row:
        raise HTTPException(status_code=404, detail="报名条目不存在")
    warn = None
    if row["status"] == "imported":
        c_row = db.rowdict(conn.execute(
            "SELECT number FROM competitors WHERE competition_id=? AND name=? AND project_code=?",
            (competition_id, row["name"], row["projects"])).fetchone())
        if c_row:
            # 已有评分记录的背号不可删（成绩数据不可丢）——走成绩撤销流程
            scored = conn.execute(
                "SELECT COUNT(*) c FROM score_records sr WHERE sr.event_id IN "
                "(SELECT id FROM events WHERE competition_id=? AND project_code=?) AND sr.competitor_number=?",
                (competition_id, row["projects"], c_row["number"])).fetchone()["c"]
            if scored:
                raise HTTPException(status_code=400,
                                    detail="该条目已有评分记录，删除将影响已出成绩——请先在成绩中心撤销后再删除")
            # R174l 场次保持不变：仅把该背号从本项目的上场名单移除（此前直接拒绝，
            # 生成赛程后报名管理被阻断）。未开赛的场次移除安全；开赛中的场次
            # 移除后该背号不再出现在后续检录/评分，已出成绩不受影响。
            conn.execute(
                "DELETE FROM event_competitors WHERE competitor_number=? AND event_id IN "
                "(SELECT id FROM events WHERE competition_id=? AND project_code=?)",
                (c_row["number"], competition_id, row["projects"]))
            conn.execute(
                "DELETE FROM competitors WHERE competition_id=? AND name=? AND project_code=?",
                (competition_id, row["name"], row["projects"]))
            warn = "已同步从本项目上场名单移除（背号 %s，场次未变动）" % c_row["number"]
    conn.execute("DELETE FROM registrations WHERE competition_id=? AND id=?", (competition_id, reg_id))
    conn.commit()
    _audit(_actor_name(s), "reg_delete", "comp:{0}:reg:{1}".format(competition_id, reg_id),
           "删除 {0}（{1}）项目 {2}，原状态 {3}{4}".format(
               row["name"], row["contact_phone"] or "-", row["projects"], row["status"],
               "｜" + warn if warn else ""), _client_ip(request))
    return {"ok": True, "warning": warn}


@app.post("/api/events/{competition_id}/registrations/review")
async def api_registrations_review(competition_id: int, request: Request = None):
    s = require_admin(request)
    ca = _compadmin(request)
    if ca and ca["comp_id"] != competition_id:
        raise HTTPException(status_code=403, detail="赛事管理员仅可操作自己的赛事")
    body = await request.json()
    ids = [int(x) for x in (body.get("ids") or []) if str(x).isdigit()]
    action = body.get("action")
    if action not in ("approve", "reject", "pending"):
        raise HTTPException(status_code=400, detail="action 须为 approve/reject/pending")
    if not ids:
        raise HTTPException(status_code=400, detail="未选择报名条目")
    # R174f 取消「已通过未编入」中间态：审核通过直落名单（imported）
    st_map = {"approve": "imported", "reject": "rejected", "pending": "pending"}
    note = str(body.get("review_note") or "")[:200]
    conn = db.get_db()
    qmarks = ",".join("?" * len(ids))
    conn.execute("UPDATE registrations SET status=?, review_note=?, reviewed_at=datetime('now','localtime') "
                 "WHERE competition_id=? AND id IN ({0})".format(qmarks),
                 (st_map[action], note, competition_id) + tuple(ids))
    conn.commit()
    _audit(_actor_name(s), "reg_review", "comp:{0}".format(competition_id),
           "{0} {1} 条（{2}）".format(action, len(ids), note), _client_ip(request))
    # R174e 审核通过即自动编入参赛名单：全部「已通过」条目幂等编入（同人一号、
    # 互报去重、已在名单跳过），名单实时跟随审核结果。聚合超限等硬校验失败
    # 不阻断「通过」本身——通过生效，编入错误带回给前端提示（处理后可重试）。
    conv = None
    conv_err = None
    if action == "approve":
        # 编入失败（如聚合超限）→ 条目回到待审核并注明原因，处理后再审
        want = ",".join("?" * len(ids))
        arows = db.rows(conn.execute(
            "SELECT * FROM registrations WHERE competition_id=? "
            "AND id IN ({0}) ORDER BY id".format(want),
            tuple([competition_id] + ids)))
        if arows:
            try:
                conv = _convert_registrations_core(conn, competition_id, arows)
                conn.commit()
                _audit(_actor_name(s), "reg_auto_convert", "comp:{0}".format(competition_id),
                       "编入 {0} 条（{1} 人 {2} 行名单；跳过 {3}）".format(
                           conv["entries"], conv["persons"], conv["rows"], len(conv["skipped"])),
                       _client_ip(request))
            except ValueError as e:
                conn.rollback()
                conn.execute(
                    "UPDATE registrations SET status='pending', "
                    "review_note=COALESCE(review_note,'')||?, reviewed_at=datetime('now','localtime') "
                    "WHERE competition_id=? AND id IN ({0})".format(want),
                    ("｜自动编入失败，退回待审核：%s" % e, competition_id) + tuple(ids))
                conn.commit()
                conv_err = str(e)
                _audit(_actor_name(s), "reg_auto_convert", "comp:{0}".format(competition_id),
                       "自动编入失败，退回待审核：{0}".format(conv_err), _client_ip(request))
    return {"ok": True, "updated": len(ids), "convert": conv, "convert_error": conv_err}


def _desired_projects(conn, competition_id, real_name):
    """R173c 选手「当前有效报项」集合（名单同步与编入硬校验共用）。

    按最新一条非驳回行的联系手机号锁定账号：同账号（同手机号）的全部非驳回行
    取并集——R173c 变更感知覆盖下，未变更的 approved/imported 行跨批次保留，
    若只取最新批次会把保留项漏掉（名单同步误删在册项目）。跨手机号的旧账号
    行不算（同名跨手机号=不同账号，由查重警告交管理员裁决）。"""
    latest_row = conn.execute(
        "SELECT contact_phone FROM registrations WHERE competition_id=? AND name=? "
        "AND status!='rejected' ORDER BY id DESC LIMIT 1",
        (competition_id, real_name)).fetchone()
    desired = set()
    if latest_row is None:
        return desired
    ph = (latest_row["contact_phone"] or "").strip()
    if ph:
        rr_rows = db.rows(conn.execute(
            "SELECT projects FROM registrations WHERE competition_id=? AND name=? "
            "AND status!='rejected' AND COALESCE(contact_phone,'')=?",
            (competition_id, real_name, ph)))
    else:
        rr_rows = db.rows(conn.execute(
            "SELECT projects FROM registrations WHERE competition_id=? AND name=? "
            "AND status!='rejected'", (competition_id, real_name)))
    for rr in rr_rows:
        desired.update(p0 for p0 in (rr["projects"] or "").split(",") if p0)
    return desired


def _sync_roster_drops(conn, competition_id, real_name):
    """R173c 名单同步（编入与提交侧共用）：该选手当前有效报项中不再存在的
    在册项目 → 从名单移除；已编排场次的报告人工退赛。返回 skipped 列表。"""
    existing_comps = db.rows(conn.execute(
        "SELECT name, project_code, number, partner FROM competitors WHERE competition_id=?", (competition_id,)))
    desired = _desired_projects(conn, competition_id, real_name)
    skipped = []
    for c_row in [c for c in existing_comps if _reg_norm(c["name"]) == _reg_norm(real_name)]:
        if c_row["project_code"] in desired:
            continue
        refs = conn.execute(
            "SELECT COUNT(*) c FROM event_competitors ec JOIN events e ON e.id=ec.event_id "
            "WHERE ec.competitor_number=? AND e.competition_id=?",
            (c_row["number"], competition_id)).fetchone()["c"]
        if refs:
            skipped.append({"id": None, "name": c_row["name"], "code": "",
                            "reason": "项目 %s 已编排场次，无法自动移除——请通过退赛处理"
                                      % (c_row["project_code"],)})
            continue
        conn.execute(
            "DELETE FROM competitors WHERE competition_id=? AND name=? AND project_code=?",
            (competition_id, c_row["name"], c_row["project_code"]))
        skipped.append({"id": None, "name": c_row["name"], "code": "",
                        "reason": "覆盖提交放弃该项目 %s——已从名单移除（背号 %s）"
                                  % (c_row["project_code"], c_row["number"])})
    return skipped


def _convert_registrations_core(conn, competition_id, rows, start_number=None):
    """R152 同人一号编入核心（R170 提取共享：端点 + AI 工具）。

    rows: 已通过报名（dict 列表，含 id/name/partner/projects/unit/unit_self/role/
          partner_unit/partner_role/team_members/submit_code）。
    返回 {entries, persons, rows(created), numbers, next, skipped, unit_conflicts}。
    调用方负责 _audit 和 SSE 发布。"""
    # ① 重复搭档去重（互报，R171m 逐项目舞伴）：同一 {选手×搭档×项目} 只编最早一条，
    #    该条目的其余项目与该选手的其他项目不受影响。
    def _reg_partners_of(r):
        try:
            d = json.loads(r.get("partners") or "{}")
            return {str(k): str(v).strip() for k, v in d.items() if str(v).strip()} if isinstance(d, dict) else {}
        except (ValueError, TypeError):
            return {}

    pform_by_code = {p["code"]: p["pform"] for p in db.rows(conn.execute(
        "SELECT code, pform FROM projects WHERE competition_id=?", (competition_id,)))}
    ordered = []
    skipped = []
    seen_pair_proj = {}   # (frozenset({选手,搭档}), 项目) -> 首条报名 id
    skip_projects = {}    # 报名 id -> {项目编号}（重复搭档的项目不编）
    # R173 既有名单快照（预扫描的跨批次互报幂等需要，提前加载）
    existing_comps = db.rows(conn.execute(
        "SELECT name, project_code, number, partner FROM competitors WHERE competition_id=?", (competition_id,)))
    skip_reason = {}   # R173 (rid, proj) -> 原因文本：skip_projects 统一注册，组循环按此跳过
    for r in rows:
        r = dict(r)
        projs = [x for x in (r["projects"] or "").split(",") if x]
        prt = _reg_partners_of(r)
        for proj in projs:
            if pform_by_code.get(proj) != "double":
                continue
            pn = (prt.get(proj) or r["partner"] or "").strip()
            if not pn:
                continue
            # R173 跨批次互报幂等：对方侧的同对同项目行已在名单（此前单独编入过）
            # → 本条跳过；同批互报仍由 seen_pair_proj 去重（两条路径互补）。
            other = next((c for c in existing_comps
                          if c["project_code"] == proj
                          and _reg_norm(c["name"]) == _reg_norm(pn)
                          and _reg_norm(c["partner"] or "") == _reg_norm(r["name"])), None)
            if other is not None:
                skip_projects.setdefault(r["id"], set()).add(proj)
                skip_reason[(r["id"], proj)] = "互报对方已在名单——同对同项目只保留一对背号"
                continue
            key = (frozenset((_reg_norm(r["name"]), _reg_norm(pn))), proj)
            if key in seen_pair_proj:
                first = seen_pair_proj[key]
                if first != r["id"]:
                    skip_projects.setdefault(r["id"], set()).add(proj)
                    skip_reason[(r["id"], proj)] = "重复报名：同搭档同项目已有更早条目"
                continue
            seen_pair_proj[key] = r["id"]
        ordered.append(r)
    for rid, ps in skip_projects.items():
        r0 = next((r for r in rows if r["id"] == rid), None)
        skipped.append({"id": rid, "name": r0["name"] if r0 else "?", "code": (r0["submit_code"] if r0 else "") or "",
                        "reason": "；".join("%s（未重复编入 %s）" % (skip_reason.get((rid, p0), "重复报名"), p0)
                                            for p0 in sorted(ps))})

    # ② 同人一号分组（按归一姓名），组内按条目序取单位/项目并集
    known = {r["number"] for r in db.rows(conn.execute(
        "SELECT number FROM competitors WHERE competition_id=?", (competition_id,)))}
    maxn = 100
    for n in known:
        try:
            maxn = max(maxn, int(n))
        except (TypeError, ValueError):
            pass
    nxt = int(start_number) if start_number and str(start_number).isdigit() and int(start_number) > 0 else maxn + 1
    have = {(_reg_norm(c["name"]), c["project_code"]) for c in existing_comps}   # 快照已在预扫描前加载（R173）

    groups = {}
    for r in ordered:
        groups.setdefault(_reg_norm(r["name"]), []).append(r)
    # R173 选手「最新有效提交批次」的项目集合（desired）：与 R171x 名单同步同源——
    # 覆盖=完全替换，历史 imported 行只是审核留痕。批次用最大 id 行的 batch_id 锁定
    # （batch_id 随机不可比；created_at 秒级分辨率会误并同秒提交）。
    # R171w/R173 编入硬校验（终态口径）：编入后该选手在名单的项目数 =
    # (既有名单 ∩ desired) ∪ 本批新项目——只数本批会漏掉跨手机号/跨批次错位编入
    # （旧批次 disjoint 项目在位时编入第二批，终态名单可达限报两倍）；而放弃的
    # 旧项目将被名单同步移除，不应计入。超限整体 400 拒绝编入。
    _comp_row = db.rowdict(conn.execute(
        "SELECT reg_max_projects FROM competitions WHERE id=?", (competition_id,)).fetchone())
    max_p = (_comp_row or {}).get("reg_max_projects") or 0
    if max_p:
        for norm_name, grp in groups.items():
            desired_chk = _desired_projects(conn, competition_id, grp[0]["name"])
            existing_chk = {c["project_code"] for c in existing_comps
                            if _reg_norm(c["name"]) == norm_name}
            batch_chk = {p for r in grp for p in (r["projects"] or "").split(",") if p}
            cnt = len((existing_chk & desired_chk) | batch_chk)
            if cnt > max_p:
                raise ValueError(
                    "选手 %s 编入后名单将有 %d 项，超过限报 %d 项——请先驳回/清理其多余报名条目"
                    % (grp[0]["name"], cnt, max_p))
    # R174i 参与者级终态限报（舞伴与报项选手同层级）：编入后名单终态中，
    # 每名参与者（报项选手 + 被填报舞伴）参与的distinct项目数不得超限。
    if max_p:
        end_proj, end_name = {}, {}
        for c0 in existing_comps:
            d0 = _desired_projects(conn, competition_id, c0["name"])
            if c0["project_code"] in d0:
                k0 = _reg_norm(c0["name"])
                end_proj.setdefault(k0, set()).add(c0["project_code"])
                end_name.setdefault(k0, c0["name"])
        for r0 in ordered:
            for p0 in (r0["projects"] or "").split(","):
                if not p0:
                    continue
                k0 = _reg_norm(r0["name"])
                end_proj.setdefault(k0, set()).add(p0)
                end_name.setdefault(k0, r0["name"])
                if pform_by_code.get(p0) == "double":
                    pv = _reg_norm((r0["partner"] or "").strip())
                    if pv:
                        end_proj.setdefault(pv, set()).add(p0)
                        end_name.setdefault(pv, (r0["partner"] or "").strip())
        for k0, ps in end_proj.items():
            if len(ps) > max_p:
                raise ValueError(
                    "选手 %s（含被填报舞伴）编入后将参与 %d 项，超过限报 %d 项——请调整其报名后再编入"
                    % (end_name[k0], len(ps), max_p))
    created, used = 0, []
    unit_conflicts = []
    for norm_name, grp in sorted(groups.items(), key=lambda kv: kv[1][0]["id"]):
        # R171m：组内若没有任何可编项目（互报重复把全部项目跳掉）→ 不占背号
        pending = []
        seen_pre = set()
        for r0 in grp:
            prt0 = _reg_partners_of(r0)
            for proj in [x for x in (r0["projects"] or "").split(",") if x]:
                if proj in skip_projects.get(r0["id"], set()) or proj in seen_pre:
                    continue
                exist_row = next((c for c in existing_comps
                                  if _reg_norm(c["name"]) == _reg_norm(r0["name"])
                                  and c["project_code"] == proj), None)
                if exist_row is not None:
                    # R171v 编入幂等升级：已在名单 → 更新舞伴（编入后改舞伴生效），背号不变
                    partner_for = ""
                    if pform_by_code.get(proj) == "double":
                        partner_for = (prt0.get(proj) or r0["partner"] or "").strip()
                    old_pt = (exist_row["partner"] or "").strip()
                    if partner_for and old_pt != partner_for:
                        conn.execute(
                            "UPDATE competitors SET partner=? WHERE competition_id=? AND number=? AND project_code=?",
                            (partner_for, competition_id, exist_row["number"], proj))
                        skipped.append({"id": r0["id"], "name": r0["name"], "code": r0["submit_code"] or "",
                                        "reason": "舞伴已更新：%s → %s（背号 %s 不变）"
                                                  % (old_pt or "无", partner_for, exist_row["number"])})
                    else:
                        skipped.append({"id": r0["id"], "name": r0["name"], "code": r0["submit_code"] or "",
                                        "reason": "项目 %s 已在正式名单中（幂等跳过）" % proj})
                    continue
                seen_pre.add(proj)
                pending.append((r0, proj, prt0))
        # R171x 名单同步（覆盖对称闭环）：该选手已编入名单、但其最新一次有效提交中
        # 不再存在的项目 → 从名单移除（未编排进任何场次的才移除；已进场次则报告
        # 人工退赛）。desired 取最新有效提交批次（覆盖=完全替换；历史 imported 行
        # 只是审核留痕，不应把 desired 撑大——批次用最大 id 行的 batch_id 锁定，
        # 避免 created_at 秒级分辨率下同秒提交误并）。幂等空编组也要走同步，
        # 否则「覆盖后仅剩已编入项目」的提交永远不会触发移除。
        def _sync_drops():
            skipped.extend(_sync_roster_drops(conn, competition_id, grp[0]["name"]))
        if not pending:
            for r0 in grp:
                conn.execute("UPDATE registrations SET status='imported', reviewed_at=datetime('now','localtime') WHERE id=?",
                             (r0["id"],))
            _sync_drops()
            continue
            for r0 in grp:
                conn.execute("UPDATE registrations SET status='imported', reviewed_at=datetime('now','localtime') WHERE id=?",
                             (r0["id"],))
            continue
        # R174e 跨批次同人同号：该选手已在册 → 沿用既有背号与单位（单位以最早条目为准）。
        # 此前分批编入（自动编入/分次转正）会给同人再发新号，破坏一人一号。
        exist_any = conn.execute(
            "SELECT number, unit FROM competitors WHERE competition_id=? AND name=? LIMIT 1",
            (competition_id, grp[0]["name"])).fetchone()
        if exist_any:
            num = exist_any["number"]
            unit = (exist_any["unit"] or "").strip() or ((grp[0]["unit"] or grp[0]["unit_self"]) or "").strip()
            known.add(num)
            used.append(num)
        else:
            while str(nxt) in known:
                nxt += 1
            num = str(nxt)
            known.add(num)
            used.append(num)
            units = {((r["unit"] or r["unit_self"]) or "").strip() for r in grp}
            units.discard("")
            unit = ((grp[0]["unit"] or grp[0]["unit_self"]) or "").strip()
            if len(units) > 1:
                unit_conflicts.append({"name": grp[0]["name"], "units": sorted(units),
                                       "kept": unit, "numbers": [r["id"] for r in grp]})
        seen_projs = set()
        for r in grp:
            prt = _reg_partners_of(r)
            for proj in [x for x in (r["projects"] or "").split(",") if x]:
                if proj in skip_projects.get(r["id"], set()):
                    continue
                # R171m 按项目舞伴：partners[项目] 优先；单人项目一律无搭档
                partner_for = "" if pform_by_code.get(proj) != "double" else (prt.get(proj) or r["partner"] or "").strip()
                key = (_reg_norm(r["name"]), proj)
                if key in have:
                    # R171v 编入幂等升级：选手+项目已在名单 → 更新舞伴（编入后改舞伴生效），不重复建行
                    import logging as _lg
                    _lg.getLogger("uvicorn.error").warning(
                        "DBG-HAVE key=%s pfor=%s", key, partner_for)
                    exist = next((c for c in existing_comps
                                  if _reg_norm(c["name"]) == key[0] and c["project_code"] == proj), None)
                    old_pt = (exist["partner"] or "").strip() if exist else ""
                    _lg.getLogger("uvicorn.error").warning("DBG-HAVE old_pt=%s", old_pt)
                    if partner_for and old_pt != partner_for:
                        conn.execute(
                            "UPDATE competitors SET partner=? WHERE competition_id=? AND name=? AND project_code=?",
                            (partner_for, competition_id, r["name"], proj))
                        skipped.append({"id": r["id"], "name": r["name"], "code": r["submit_code"] or "",
                                        "reason": "舞伴已更新：%s → %s（背号 %s 不变）"
                                                  % (old_pt or "无", partner_for, exist["number"])})
                    else:
                        skipped.append({"id": r["id"], "name": r["name"], "code": r["submit_code"] or "",
                                        "reason": "项目 %s 已在正式名单中（幂等跳过）" % proj})
                    continue
                have.add(key)
                if proj in seen_projs:
                    skipped.append({"id": r["id"], "name": r["name"], "code": r["submit_code"] or "",
                                    "reason": "项目 %s 与条目 #%d 重复，未重复编入" % (proj, grp[0]["id"])})
                    continue
                seen_projs.add(proj)
                cur = conn.execute(
                    "INSERT INTO competitors(competition_id, number, project_code, name, unit, role, partner, partner_unit, partner_role) "
                    "VALUES(?,?,?,?,?,?,?,?,?)",
                    (competition_id, num, proj, r["name"], unit, r["role"],
                     partner_for, r["partner_unit"], r["partner_role"]))
                try:
                    tm = json.loads(r["team_members"] or "[]")
                except (ValueError, TypeError):
                    tm = []
                for k, mname in enumerate([str(x).strip() for x in tm if str(x).strip()][:60]):
                    conn.execute("INSERT INTO team_members(competition_id, competitor_id, name, ord) VALUES(?,?,?,?)",
                                 (competition_id, cur.lastrowid, mname, k))
                created += 1
        for r in grp:
            conn.execute("UPDATE registrations SET status='imported', reviewed_at=datetime('now','localtime') WHERE id=?",
                         (r["id"],))
        _sync_drops()
        nxt += 1
    conn.commit()
    return {"entries": len(rows), "persons": len(used), "rows": created,
            "numbers": used[:20], "next": nxt,
            "skipped": skipped, "unit_conflicts": unit_conflicts}


@app.post("/api/events/{competition_id}/registrations/convert")
async def api_registrations_convert(competition_id: int, request: Request = None):
    """审核通过 → 转正式名单（R152 同人一号口径）：

    - 一人一号：同一选手姓名的多条报名合并为一个背号（项目并集，各项目一行、
      搭档按各自条目填写）；此前每条一个号，同名跨条目会违反一人一号。
    - 重复搭档去重：无序 {选手, 搭档} 相同且项目有交集的报名（选手与舞伴互报）只编入
      最早一条，其余条目标记「已编入（重复跳过）」并报告——裁判名单/检录名单不出现同对两组号。
    - 单位冲突：同名多单位时以最早条目为单位编入，报告冲突供管理员事后修正名单。
    - 幂等保护：选手+项目已在正式名单（如重复点击/已导入 CSV）→ 跳过该行并报告。
    """
    s = require_admin(request)
    ca = _compadmin(request)
    if ca and ca["comp_id"] != competition_id:
        raise HTTPException(status_code=403, detail="赛事管理员仅可操作自己的赛事")
    body = await request.json()
    conn = db.get_db()
    rows = db.rows(conn.execute(
        "SELECT * FROM registrations WHERE competition_id=? AND status='approved' ORDER BY id",
        (competition_id,)))
    if body.get("ids"):
        want = {int(x) for x in body["ids"] if str(x).isdigit()}
        rows = [r for r in rows if r["id"] in want]
    if not rows:
        # R174e 审核通过即自动编入后，approved 常年为空——空集属正常态，返回零值而非报错
        return {"ok": True, "entries": 0, "persons": 0, "rows": 0, "numbers": [],
                "next": None, "skipped": [], "unit_conflicts": []}

    try:
        result = _convert_registrations_core(conn, competition_id, rows, body.get("start_number"))
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    _audit(_actor_name(s), "reg_convert", "comp:{0}".format(competition_id),
           "转化 {0} 条报名 → {1} 人 {2} 行名单（号 {3}…；跳过 {4}，单位冲突 {5}）".format(
               result["entries"], result["persons"], result["rows"],
               result["numbers"][0] if result["numbers"] else "-", len(result["skipped"]), len(result["unit_conflicts"])),
           _client_ip(request))
    sse.bus.publish(competition_id, "schedule_changed", {"converted": result["entries"]})
    return {"ok": True, **result}


@app.get("/api/events/{competition_id}/registrations/export")
async def api_registrations_export(competition_id: int, request: Request = None):
    """报名明细 CSV 导出（审核用全字段）。"""
    require_admin(request)
    comp = _comp_or_404(competition_id)
    conn = db.get_db()
    rows = db.rows(conn.execute(
        "SELECT * FROM registrations WHERE competition_id=? ORDER BY status, id", (competition_id,)))
    pnames = _project_names(conn, competition_id)
    st_map = {"pending": "待审核", "approved": "已通过", "rejected": "未通过", "imported": "已编入名单"}
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(["状态", "模式", "提交码", "单位", "联系人", "联系电话", "选手姓名", "选手单位",
                "选手身份", "搭档姓名", "搭档单位", "搭档身份", "报名项目", "备注", "审核备注", "提交时间"])
    for r in rows:
        projs = "；".join(pnames.get(p, p) for p in (r["projects"] or "").split(",") if p)
        w.writerow([st_map.get(r["status"], r["status"]), r["mode"], r["submit_code"], r["unit"],
                    r["contact_name"], r["contact_phone"], r["name"], r["unit_self"], r["role"],
                    r["partner"], r["partner_unit"], r["partner_role"], projs, r["note"],
                    r["review_note"], r["created_at"]])
    return Response(buf.getvalue().encode("utf-8-sig"),
                    media_type="text/csv",
                    headers={"Content-Disposition": "attachment; filename=registrations-{0}.csv".format(competition_id)})


@app.get("/api/public/events/{competition_id}/schedule")
async def api_public_schedule(competition_id: int, request: Request = None):
    comp = _public_comp_or_404(competition_id, request)
    events = db.rows(db.get_db().execute(
        "SELECT id, code,name,project_code,round,status FROM events WHERE competition_id=? ORDER BY project_code, round, code",
        (competition_id,)))
    return {"competition": comp, "events": events}


@app.get("/api/public/events/{competition_id}/results")
async def api_public_results(competition_id: int, request: Request = None, scope: str = "published"):
    _public_comp_or_404(competition_id, request)
    # scope 参数保留（v0.2.3 正文单态：仅 published）；明细不对公开端暴露（D5）
    comp = _current_competition(request)
    out = []
    if comp and comp["id"] == competition_id:
        for ev in db.rows(db.get_db().execute(
                "SELECT * FROM events WHERE competition_id=? AND published=1", (competition_id,))):
            res = load_results(ev["id"])
            if res:
                out.append({"code": ev["code"], "name": ev["name"], "round": ev["round"],
                            "overall": res["overall_results"]})
    return {"results": out}


@app.get("/api/public/events/{competition_id}/team-standings")
async def api_team_standings_public(competition_id: int, request: Request = None):
    _public_comp_or_404(competition_id, request)
    return _team_standings(competition_id, published_only=True)


@app.get("/api/public/events/{competition_id}/screen-state")
async def api_screen_state(competition_id: int, request: Request = None):
    comp = _public_comp_or_404(competition_id, request)
    conn = db.get_db()
    scoring = db.rows(conn.execute(
        "SELECT code,name,project_code,round,run_seq FROM events WHERE competition_id=? AND status='scoring'",
        (competition_id,)))
    payload = _public_payload(comp) or {"published_results": [], "events": []}
    if payload.get("competition"):
        SCREEN_CONTROL["comp_id"] = payload["competition"]["id"]
    return {"competition": payload["competition"], "scoring_now": scoring,
            "published_results": payload["published_results"],
            "team_standings": _team_standings(comp["id"], published_only=True),
            "pn": _proj_labels(conn, competition_id),
            "forced_mode": SCREEN_CONTROL.get("mode", "auto"),
            "forced_event_id": SCREEN_CONTROL.get("event_id"),
            "updated_at": int(time.time())}


# ------------------------------------------------- run order（防连场编排，FR-J 系增强）
def _roster_set(ceid):
    return {r["competitor_number"] for r in db.rows(db.get_db().execute(
        "SELECT competitor_number FROM event_competitors WHERE event_id=?", (ceid,)))}


def _pending_events(competition_id):
    return db.rows(db.get_db().execute(
        "SELECT id,code,name,project_code,round,run_seq FROM events "
        "WHERE competition_id=? AND status='pending' "
        "ORDER BY COALESCE(run_seq, 9999), round, project_code, code",
        (competition_id,)))


@app.get("/events/{competition_id}/runboard", response_class=HTMLResponse)
async def runboard_page(request: Request, competition_id: int):
    require_admin(request)
    comp = _comp_or_404(competition_id)
    return templates.TemplateResponse(request, "runboard.html", {"request": request, "comp": comp})


def _advancement_backfilled(conn, ev, res=None):
    """R149 晋级回填状态：本场晋级者是否已全部进入下一轮（同项目同轮+1 的全部分场）名单。
    决赛/无下一轮 → True（不适用）。此前「晋级待确认」只按「已发布且有下一轮」判定，
    确认回填之后提示与红色主按钮仍常驻（总览、结果中心、执行总表三处都认不出「已确认」）。"""
    if not ev.get("advancement_count"):
        return True
    nxt = [r["id"] for r in db.rows(conn.execute(
        "SELECT id FROM events WHERE competition_id=? AND project_code=? AND round=?",
        (ev["competition_id"], ev["project_code"], ev["round"] + 1)))]
    if not nxt:
        return True
    res = res or load_results(ev["id"])
    adv = {str(r["competitor_number"]) for r in ((res or {}).get("overall_results") or [])
           if r.get("advancement_status")}
    if not adv:
        return False
    ph = ",".join("?" * len(nxt))
    placed = {r["competitor_number"] for r in db.rows(conn.execute(
        "SELECT DISTINCT competitor_number FROM event_competitors WHERE event_id IN ({0})".format(ph), nxt))}
    return adv <= placed


@app.get("/api/events/{competition_id}/runboard")
async def api_runboard(competition_id: int, request: Request = None):
    """R100 赛程执行总表聚合：全部场次的 状态/检录/评分进度/结果摘要/播报态 一次拉取，
    供比赛控制总表单页完成所有高频动作（开场/检录/发布/撤回/播报走既有端点）。"""
    require_admin(request)
    _comp_or_404(competition_id)
    conn = db.get_db()
    judges_n = len(judges_of(competition_id))
    next_rounds = {(r["project_code"], r["round"]) for r in conn.execute(
        "SELECT DISTINCT project_code, round FROM events WHERE competition_id=?", (competition_id,))}
    out = []
    for ev in db.rows(conn.execute(
            "SELECT * FROM events WHERE competition_id=? "
            "ORDER BY COALESCE(run_seq, 9999), round, project_code, code", (competition_id,))):
        dances = dances_of(ev["id"])
        roster_list = roster(ev["id"])
        checked = checked_roster(ev["id"])
        pairs = conn.execute(
            "SELECT COUNT(DISTINCT judge_code || '|' || dance_name) c FROM score_records WHERE event_id=?",
            (ev["id"],)).fetchone()["c"]
        eff_n, _au = _event_judges(ev, competition_id)
        total_pairs = len(eff_n) * len(dances) if dances else 0
        top3 = []
        res = load_results(ev["id"])
        if res and res.get("overall_results"):
            for r0 in sorted(res["overall_results"], key=lambda x: x["rank"])[:3]:
                top3.append({"rank": r0["rank"], "number": str(r0["competitor_number"]),
                             "total": r0.get("total_score")})
        # 评分矩阵（judge × dance 提交态，展开行用）
        mat = {}
        for r0 in conn.execute(
                "SELECT DISTINCT judge_code, dance_name FROM score_records WHERE event_id=?", (ev["id"],)):
            mat.setdefault(r0["dance_name"], []).append(r0["judge_code"])
        eff, assigned_used = _event_judges(ev, competition_id)
        out.append({
            "id": ev["id"], "code": ev["code"], "name": ev["name"],
            "project": ev["project_code"], "round": ev["round"],
            "status": ev["status"], "published": bool(ev["published"]),
            "announced": bool(ev["announced"]), "run_seq": ev["run_seq"],
            "scoring_type": ev["scoring_type"], "advancement_count": ev["advancement_count"] or 0,
            "has_next": (ev["project_code"], ev["round"] + 1) in next_rounds,
            "adv_done": _advancement_backfilled(conn, ev, res),
            "cert_needed": ev["status"] == "published" and ev["scoring_type"] in ("顺位法", "评分制"),
            "cert_printed": bool(ev["cert_printed_at"]) if "cert_printed_at" in ev.keys() else False,
            "dances": dances, "roster": roster_list, "checked": checked,
            "current_dance": (ev["current_dance"] if "current_dance" in ev.keys() else "") or "",
            "is_current": bool(ev["current_dance"]) and ev["status"] == "scoring",
            "judges_total": judges_n, "judges_eff": eff, "judges_assigned_on": assigned_used,
            "submitted_pairs": pairs, "total_pairs": total_pairs,
            "top3": top3, "matrix": mat,
        })
    judges_names = {r["code"]: r["name"] for r in db.rows(conn.execute(
        "SELECT code, name FROM judges WHERE competition_id=?", (competition_id,)))}
    return {"events": out, "judges_total": judges_n, "judges_all": judges_of(competition_id),
            "judges_names": judges_names,
            "judges_disabled": _disabled_judges(competition_id)}


@app.get("/api/events/{competition_id}/run-order")
async def api_run_order_get(competition_id: int, request: Request = None):
    """当前已保存的比赛顺序（仅待赛场次）；roster 供前端重排时自算连场数；
    category/is_group/is_showcase 为编排维度（R147）。"""
    require_admin(request)
    _comp_or_404(competition_id)
    conn = db.get_db()
    items = []
    pcats = {r["code"]: (r["category"] or "").strip() for r in db.rows(conn.execute(
        "SELECT code, category FROM projects WHERE competition_id=?", (competition_id,)))}
    for e in _pending_events(competition_id):
        rs = _roster_set(e["id"])
        d0 = _event_dims(e["name"], dances_of(e["id"]), len(rs), pcats.get(e["project_code"], ""))
        items.append({"ceid": e["id"], "code": e["code"], "name": e["name"],
                      "project": e["project_code"], "round": e["round"],
                      "run_seq": e["run_seq"], "roster": sorted(rs), **d0})
    return {"order": items}


@app.get("/api/events/{competition_id}/run-order/proposal")
async def api_run_order_proposal(competition_id: int, request: Request = None):
    """自动排序建议（R147 多维度）：①同项目轮次依赖（低轮未齐不得进高轮，预赛段在前决赛段在后）；
    ②大类聚段——拉丁/摩登/交谊舞各自连排，跨大类选手不反复换装；③集体项目连排（同大类段内）；
    ④表演型（队列舞等多对逐个上场）固定压轴；段内贪心保持相邻场次选手重叠最少（防连场），
    块首取人数最少者降低开场压力。"""
    require_admin(request)
    _comp_or_404(competition_id)
    pending = _pending_events(competition_id)
    rosters = {e["id"]: _roster_set(e["id"]) for e in pending}
    dims = {e["id"]: _event_dims(e["name"], dances_of(e["id"]), len(rosters[e["id"]])) for e in pending}
    order, overlaps = [], []
    last = set()

    def push(e):
        nonlocal last
        overlaps.append(len(rosters[e["id"]] & last) if order else 0)
        order.append(e)
        last = rosters[e["id"]]

    normal = [e for e in pending if not dims[e["id"]]["is_showcase"]]
    showcase = [e for e in pending if dims[e["id"]]["is_showcase"]]
    max_round = max((e["round"] for e in pending), default=1)
    remaining = {e["id"]: e for e in normal}
    for rnd in range(1, max_round + 1):
        layer = [e for e in remaining.values() if e["round"] == rnd]
        blocks = {}
        for e in layer:
            blocks.setdefault(dims[e["id"]]["category"], []).append(e)
        # 大类块排序：场次数多者先（聚成大段减少碎片），同数按类别名（确定性）
        for cat in sorted(blocks, key=lambda c: (-len(blocks[c]), c)):
            block = blocks[cat][:]
            block.sort(key=lambda e: (len(rosters[e["id"]]), e["project_code"], e["code"]))
            while block:
                if order:
                    best = min(block, key=lambda e: (len(rosters[e["id"]] & last),
                                                     len(rosters[e["id"]]), e["code"]))
                else:
                    best = min(block, key=lambda e: (len(rosters[e["id"]]), e["code"]))
                push(best)
                block.remove(best)
                del remaining[best["id"]]
        # 低轮未排完不得进高轮（轮次依赖兜底，异常场景）
        leftover_low = [e for e in remaining.values() if e["round"] <= rnd]
        for e in sorted(leftover_low, key=lambda e: (e["round"], e["code"])):
            push(e)
            del remaining[e["id"]]
    # 表演型（队列舞等）压轴：先低轮后高轮，小队先上场
    showcase.sort(key=lambda e: (e["round"], len(rosters[e["id"]]), e["code"]))
    for e in showcase:
        push(e)
    items = [{"ceid": e["id"], "code": e["code"], "name": e["name"], "project": e["project_code"],
              "round": e["round"], "roster": sorted(rosters[e["id"]]), **dims[e["id"]]} for e in order]
    return {"order": items, "overlaps": overlaps}


@app.post("/api/events/{competition_id}/run-order")
async def api_run_order_save(competition_id: int, request: Request = None):
    """保存（或清空）比赛顺序；仅接受本赛事 pending 场次。
    R148：非清空提交必须覆盖全部待赛场次——防止客户端只传子集把其余场次顺序静默清空。"""
    require_admin(request)
    comp = _comp_or_404(competition_id)
    body = await request.json()
    order = [int(x) for x in (body.get("order") or [])]
    conn = db.get_db()
    if order:
        n_pending = conn.execute("SELECT COUNT(*) c FROM events WHERE competition_id=? AND status='pending'",
                                 (comp["id"],)).fetchone()["c"]
        uniq = set(order)
        if len(uniq) != len(order):
            raise HTTPException(status_code=400, detail="顺序中有重复场次，请刷新后重试")
        known = {r["id"] for r in db.rows(conn.execute(
            "SELECT id FROM events WHERE competition_id=? AND status='pending'", (comp["id"],)))}
        unknown = uniq - known
        if unknown:
            raise HTTPException(status_code=400, detail="包含非本赛事待赛场次，请刷新后重试")
        if n_pending != len(order):
            raise HTTPException(status_code=400,
                                detail="顺序不完整（{0}/{1} 场）——请刷新页面重新调整后保存".format(len(order), n_pending))
    conn.execute("UPDATE events SET run_seq=NULL WHERE competition_id=?", (comp["id"],))
    for pos, ceid in enumerate(order, 1):
        conn.execute("UPDATE events SET run_seq=? WHERE id=? AND competition_id=? AND status='pending'",
                     (pos, ceid, comp["id"]))
    conn.commit()
    return {"ok": True, "saved": len(order)}


@app.get("/api/public/events/{competition_id}/exports/runsheet")
async def api_runsheet_export(competition_id: int, request: Request = None, format: str = "html", seed: str = ""):
    """R72 赛程总表（出场单）：所有能确认参赛选手的场次（预赛/单轮决赛；待回填决赛无名单不列），
    每场含全部参赛选手。打乱机制：出场顺序按 seed 随机抽签——同 seed 可复现（公平可审计），
    换 seed 即重抽；每场用 seed+场次码 派生独立流，场间互不影响。"""
    import random
    comp = _public_comp_or_404(competition_id, request)
    conn = db.get_db()
    seed = (seed or "").strip() or time.strftime("%Y%m%d")
    evs = db.rows(conn.execute(
        "SELECT * FROM events WHERE competition_id=? "
        "ORDER BY COALESCE(run_seq, 9999), round, project_code, code", (competition_id,)))
    blocks = []
    for ev in evs:
        roster = db.rows(conn.execute(
            "SELECT competitor_number FROM event_competitors WHERE event_id=? ORDER BY id", (ev["id"],)))
        if not roster:
            continue   # 待回填决赛等无名单场次不列
        names = _display_names(conn, competition_id, ev["project_code"])
        unit_by_number = {c["number"]: (c["unit"] or "") for c in db.rows(conn.execute(
            "SELECT number, unit FROM competitors WHERE competition_id=?", (competition_id,)))}
        rng = random.Random("{0}:{1}".format(seed, ev["code"]))
        nums = [r["competitor_number"] for r in roster]
        rng.shuffle(nums)
        dancers = "; ".join(sorted({(ev["dances"] or "") for _ in [0]})) if False else None
        blocks.append({"ev": ev, "nums": nums, "names": names, "units": unit_by_number})

    if format == "pdf":
        # R174m 赛程总表 PDF（含选手）：按保存的出场顺序逐场列出选手名单；
        # 板块休息标记场（project_code 空）渲染为分隔行；待回填决赛不列
        from reportlab.lib.pagesizes import A4
        from reportlab.platypus import SimpleDocTemplate, Table, TableStyle, Paragraph, Spacer
        from reportlab.lib.styles import ParagraphStyle
        from reportlab.lib.enums import TA_CENTER, TA_LEFT
        from reportlab.lib import colors
        ok_font = _PdfFont.register()
        fname = "chinese" if ok_font else "Helvetica"
        tl_starts, _tl_end = _sched_rows_startmap(competition_id)   # R174p 每场开赛时间估算
        _emitted = False   # R174q 首个休息标记在第一场之前 = 开场/检录
        buf = io.BytesIO()
        doc = SimpleDocTemplate(buf, pagesize=A4, leftMargin=36, rightMargin=36, topMargin=36, bottomMargin=36)
        title_style = ParagraphStyle("T", fontName=fname, fontSize=16, alignment=TA_CENTER, spaceAfter=4)
        sub_style = ParagraphStyle("S", fontName=fname, fontSize=9, alignment=TA_CENTER, color="#555555", spaceAfter=10)
        head_style = ParagraphStyle("H", fontName=fname, fontSize=11, alignment=TA_LEFT, spaceBefore=10, spaceAfter=3)
        div_style = ParagraphStyle("D", fontName=fname, fontSize=10, alignment=TA_CENTER, color="#8a1f1f", spaceBefore=8, spaceAfter=8)
        story = [
            Paragraph(comp["name"] + " 赛程总表（含选手）", title_style),
            Paragraph("出场顺序按赛程编排 · 打印日期：" + time.strftime("%Y-%m-%d %H:%M") +
                      " · 待晋级回填的决赛场次不在列", sub_style),
            Spacer(1, 6),
        ]
        t_style = TableStyle([
            ("FONTNAME", (0, 0), (-1, -1), fname),
            ("FONTSIZE", (0, 0), (-1, -1), 9),
            ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#efece6")),
            ("GRID", (0, 0), (-1, -1), 0.4, colors.HexColor("#c9c2b6")),
            ("TOPPADDING", (0, 0), (-1, -1), 3), ("BOTTOMPADDING", (0, 0), (-1, -1), 3),
            ("LEFTPADDING", (0, 0), (-1, -1), 6),
        ])
        for ev in evs:
            if (ev.get("break_minutes") or 0) > 0:
                br_note = ("—— 开场 / 检录 %d 分钟 ——" if not _emitted else "—— 板块休息 %d 分钟 ——") % ev["break_minutes"]
                story.append(Paragraph(br_note, div_style))
            roster = db.rows(conn.execute(
                "SELECT competitor_number FROM event_competitors WHERE event_id=? ORDER BY id", (ev["id"],)))
            if not roster:
                continue
            _emitted = True
            names0 = _display_names(conn, competition_id, ev["project_code"])
            units0 = {c["number"]: (c["unit"] or "") for c in db.rows(conn.execute(
                "SELECT number, unit FROM competitors WHERE competition_id=?", (competition_id,)))}
            start_at = (" · %s 开赛" % _sched_hm(tl_starts[ev["id"]])) if ev["id"] in tl_starts else ""
            story.append(Paragraph("%s（%s · %s%s）" % (ev["name"], ev["code"], ev["scoring_type"] or "", start_at), head_style))
            data = [["出场", "背号", "选手 / 组合", "单位"]]
            for oi, r0 in enumerate(roster, 1):
                num = r0["competitor_number"]
                data.append([oi, num, names0.get(num, ""), units0.get(num, "")])
            t = Table(data, colWidths=[40, 50, 210, 150], style=t_style, repeatRows=1)
            story.append(t)
            story.append(Spacer(1, 10))
        doc.build(story)
        buf.seek(0)
        return Response(content=buf.getvalue(), media_type="application/pdf",
                        headers={"Content-Disposition": "attachment; filename=runsheet-%d.pdf" % competition_id})

    if format == "csv":
        buf = io.StringIO()
        w = csv.writer(buf)
        w.writerow(["出场序", "场次编号", "场次名称", "背番号", "选手 / 组合", "单位"])
        for bi, b in enumerate(blocks, 1):
            ev = b["ev"]
            if (ev.get("break_minutes") or 0) > 0:
                w.writerow(["——", "", "板块休息 %d 分钟" % ev["break_minutes"], "", "", ""])
            for oi, num in enumerate(b["nums"], 1):
                w.writerow([oi, ev["code"], ev["name"], num,
                            b["names"].get(num, ""), b["units"].get(num, "")])
        return PlainTextResponse(buf.getvalue(), media_type="text/csv; charset=utf-8",
                                 headers={"Content-Disposition": 'attachment; filename="runsheet-{0}-{1}.csv"'.format(competition_id, seed)})

    # html：每场一块出场单（打印友好）
    body = []
    for bi, b in enumerate(blocks, 1):
        ev = b["ev"]
        if (ev.get("break_minutes") or 0) > 0:
            body.append("<p style='text-align:center;color:#8a1f1f;font-weight:bold;margin:1.4em 0'>—— 板块休息 %d 分钟 ——</p>" % ev["break_minutes"])
        rows = "".join("<tr><td>{0}</td><td>{1}</td><td>{2}</td><td>{3}</td></tr>".format(
            oi, num, b["names"].get(num, ""), b["units"].get(num, "")) for oi, num in enumerate(b["nums"], 1))
        body.append("<h2>{0}. {1}（{2} · {3}）</h2>"
                    "<p class='muted'>出场序抽签 seed：{4}（同 seed 可复现）</p>"
                    "<table><tr><th>出场</th><th>背番号</th><th>选手 / 组合</th><th>单位</th></tr>{5}</table>".format(
                        bi, ev["name"], ev["code"], ev["scoring_type"], seed, rows))
    css = ("body{font-family:sans-serif;margin:2em}"
           "table{border-collapse:collapse;width:100%}td,th{border:1px solid #999;padding:5px 10px;text-align:left}"
           "th{background:#f5f3ef}h2{margin-top:1.6em}"
           ".muted{color:#6b7280;font-size:.85em}")
    html = ("<!doctype html><html><head><meta charset='utf-8'><title>" + comp["name"] + " 赛程总表</title>"
            "<style>" + css + "</style></head><body>"
            "<h1>" + comp["name"] + " 赛程总表（出场序抽签）</h1>"
            "<p class='muted'>抽签 seed：" + seed + " · 打印日期：" + time.strftime("%Y-%m-%d %H:%M") + " · dancetkt.com</p>"
            + "".join(body) + "</body></html>")
    return HTMLResponse(html)


@app.get("/events/{competition_id}/staff-links", response_class=HTMLResponse)
async def staff_links_page(competition_id: int, request: Request = None):
    """R100 筹备工作台 · 工作人员与直达链接：工作人员账号（marshal/host）+ 全角色免密直达链接。"""
    require_admin(request)
    comp = _comp_or_404(competition_id)
    conn = db.get_db()
    links = []
    for u in db.rows(conn.execute(
            "SELECT username, display_name, role FROM users WHERE active=1 AND "
            "((role='compadmin' AND comp_id=?) OR (role IN ('marshal','host','printer','player') AND (comp_id IS NULL OR comp_id=?))) "
            "ORDER BY role, username",
            (competition_id, competition_id))):
        links.append({"role": u["role"], "username": u["username"], "name": u["display_name"],
                      "url": _abs_url(request, _direct_link(conn, competition_id, u["role"], u["username"]))})
    for j in sorted(db.rows(conn.execute("SELECT code, name FROM judges WHERE competition_id=?", (competition_id,))), key=_natural_key):
        links.append({"role": "judge", "username": j["code"], "name": j["name"] or ("裁判" + j["code"]),
                      "url": _abs_url(request, _direct_link(conn, competition_id, "judge", j["code"]))})
    # R112b 每条链接预生成二维码（segno→PNG data URI），点击行展开扫码直达
    try:
        import segno
        for l in links:
            buf = io.BytesIO()
            segno.make(l["url"], error="m").save(buf, kind="png", scale=6, border=2)
            l["qr"] = "data:image/png;base64," + base64.b64encode(buf.getvalue()).decode()
    except ImportError:
        for l in links:
            l["qr"] = ""
    staff = db.rows(conn.execute(
        "SELECT username, display_name, role, active, created_at FROM users WHERE role IN ('host','marshal','printer') ORDER BY role, username"))
    return templates.TemplateResponse(request, "staff_links.html", {
        "request": request, "comp": comp, "links": links, "staff": staff})


@app.get("/events/{competition_id}/direct-links", response_class=HTMLResponse)
async def direct_links_page(competition_id: int, request: Request = None):
    """R100 导航归位：直达链接并入「工作人员与直达链接」。"""
    return RedirectResponse("/events/{0}/staff-links".format(competition_id), status_code=302)


@app.get("/api/events/{competition_id}/direct-links")
async def api_direct_links(competition_id: int, request: Request = None):
    """R76 为本赛事全部角色签发免密直达链接（总管理员）。链接等同口令，泄露即可重置口令作废。"""
    require_admin(request)
    conn = db.get_db()
    base = str(request.base_url).rstrip("/")
    out = []
    for u in db.rows(conn.execute(
            "SELECT username, display_name, role FROM users WHERE active=1 AND "
            "((role='compadmin' AND comp_id=?) OR (role IN ('marshal','host','printer','player') AND (comp_id IS NULL OR comp_id=?))) "
            "ORDER BY role, username",
            (competition_id, competition_id))):
        url_role = "admin" if u["role"] == "compadmin" else u["role"]
        out.append({"role": u["role"], "username": u["username"], "name": u["display_name"],
                    "url": _abs_url(request, _direct_link(conn, competition_id, url_role, u["username"]))})
    for j in sorted(db.rows(conn.execute(
            "SELECT code, name FROM judges WHERE competition_id=?", (competition_id,))), key=_natural_key):
        out.append({"role": "judge", "username": j["code"], "name": j["name"] or ("裁判" + j["code"]),
                    "url": _abs_url(request, _direct_link(conn, competition_id, "judge", j["code"]))})
    return {"links": out}


@app.get("/api/events/{competition_id}/credentials")
async def api_credentials_export(competition_id: int, request: Request = None):
    """R76c 口令表导出（赛事管理页每行「口令表」）：本赛事全部角色账号 口令+免密直达链接 一张表。
    CSV（带 BOM，Excel 直接打开）；口令为设置/重置时留档的明文——此前建的旧账号无留档，
    标「未记录」，重置一次口令即留档（重置为原值即可，直达链接不受影响）。
    R148：等同钥匙的导出必须留痕（谁、何时、哪个赛事）。"""
    s = require_admin(request)
    comp = _comp_or_404(competition_id)
    conn = db.get_db()
    _audit(_actor_name(s), "credentials_export", "comp:{0}".format(competition_id),
           comp["name"], _client_ip(request))
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(["赛事ID", "赛事名称", "角色", "用户名", "显示名", "口令", "直达链接"])
    for u in db.rows(conn.execute(
            "SELECT username, display_name, role, pw_plain FROM users WHERE active=1 AND "
            "((role='compadmin' AND comp_id=?) OR role IN ('marshal','host')) ORDER BY role, username",
            (competition_id,))):
        role_name = {"compadmin": "赛事管理员", "marshal": "检录", "host": "主持"}[u["role"]]
        url_role = "admin" if u["role"] == "compadmin" else u["role"]
        w.writerow([competition_id, comp["name"], role_name, u["username"], u["display_name"],
                    u["pw_plain"] or "（未记录，重置一次口令即留档）",
                    _abs_url(request, _direct_link(conn, competition_id, url_role, u["username"]))])
    for j in sorted(db.rows(conn.execute(
            "SELECT code, name FROM judges WHERE competition_id=?", (competition_id,))), key=_natural_key):
        w.writerow([competition_id, comp["name"], "裁判", j["code"], j["name"] or ("裁判" + j["code"]),
                    "免口令（直达链接登录）", _abs_url(request, _direct_link(conn, competition_id, "judge", j["code"]))])
    return PlainTextResponse("\ufeff" + buf.getvalue(), media_type="text/csv; charset=utf-8",
                             headers={"Content-Disposition": 'attachment; filename="credentials-{0}.csv"'.format(competition_id)})


def _strip_round_suffix(name):
    """R149：场次总表的项目名称若已以「第N轮」结尾（导出再导入即如此），拼接轮次前先去掉，避免「第1轮 第1轮」。"""
    return re.sub(r"\s*第\s*\d+\s*轮\s*$", "", str(name or "").strip())


def _clean_round_words(name):
    """R88b 项目名清洗：去掉混入名称中的轮次字样（初赛/预赛/复赛/半决赛/决赛/第N轮）。
    轮次属于场次维度（events），项目名应纯净——清洗后的名称用于入库/展示/自动赛程拼接。"""
    cleaned = re.sub(r"(初赛|预赛|复赛|半决赛|决赛|第\s*\d+\s*轮)", "", name or "").strip()
    return re.sub(r"\s{2,}", " ", cleaned)


# R94 舞种识别（复刻桌面版口径，与桌面 test_data/test_schedule.csv 一致）：
# A 三项 = 平四+慢三+交谊舞伦巴；B 两项 = 平四+交谊舞伦巴；单项取名称中的舞种词；
# 无命中兜底华尔兹（管理员可在场次编辑/赛程导入调整）。关键词长词优先，
# 避免「交谊舞伦巴」被截成「伦巴」、「维也纳华尔兹」被截成「华尔兹」。
_COMBO_DANCES = {"A三项": ["平四", "慢三", "交谊舞伦巴"], "B两项": ["平四", "交谊舞伦巴"]}
# R174q 组合组别舞种（赛程默认生成用）：名称含「大类 + A/B/C 组」的组合项目按此取全套舞种，
# 此前组合项目会回退单支华尔兹（漏舞种导致评分页缺入口、时长按 1 舞估算）。
_GROUP_COMBO_DANCES = {
    ("标准舞", "A组"): ["华尔兹", "维也纳华尔兹", "狐步", "探戈", "快步"],
    ("标准舞", "B组"): ["华尔兹", "探戈", "狐步", "快步"],
    ("标准舞", "C组"): ["华尔兹", "探戈", "快步"],
    ("摩登", "A组"): ["华尔兹", "维也纳华尔兹", "狐步", "探戈", "快步"],
    ("摩登", "B组"): ["华尔兹", "探戈", "狐步", "快步"],
    ("摩登", "C组"): ["华尔兹", "探戈", "快步"],
    ("交谊舞", "B组"): ["交谊舞平四", "交谊舞慢三", "交谊舞伦巴"],
    ("交谊舞", "C组"): ["交谊舞平四", "交谊舞伦巴"],
    ("拉丁舞", "A组"): ["桑巴", "恰恰", "伦巴", "斗牛", "牛仔"],
    ("拉丁舞", "B组"): ["桑巴", "恰恰", "伦巴", "牛仔"],
    ("拉丁舞", "C组"): ["恰恰", "伦巴", "牛仔"],
    ("拉丁", "A组"): ["桑巴", "恰恰", "伦巴", "斗牛", "牛仔"],
    ("拉丁", "B组"): ["桑巴", "恰恰", "伦巴", "牛仔"],
    ("拉丁", "C组"): ["恰恰", "伦巴", "牛仔"],
}
_DANCE_KEYWORDS = ["维也纳华尔兹", "交谊舞伦巴", "华尔兹", "探戈", "狐步", "快步",
                   "恰恰", "伦巴", "牛仔", "桑巴", "斗牛",
                   "平四", "慢三", "快三", "慢四", "吉特巴",
                   "队列舞", "团体舞", "集体舞"]   # R159：集体项目舞种推断（此前回退华尔兹，评分页无法进入）

# R147 舞种大类与集体/表演型识别（赛程编排维度）：
# 拉丁/摩登/交谊舞互为不同大类——同类场次聚段编排，避免跨大类选手反复换装；
# 队列舞/团体舞/集体舞为表演型（多对逐个上场）——固定压轴。
_KW_CATEGORY = {
    "交谊舞伦巴": "交谊舞", "维也纳华尔兹": "摩登", "华尔兹": "摩登", "探戈": "摩登",
    "狐步": "摩登", "快步": "摩登",
    "恰恰": "拉丁", "伦巴": "拉丁", "牛仔": "拉丁", "桑巴": "拉丁", "斗牛": "拉丁",
    "平四": "交谊舞", "慢三": "交谊舞", "快三": "交谊舞", "慢四": "交谊舞", "吉特巴": "交谊舞",
}
_SHOWCASE_KEYWORDS = ("队列舞", "团体舞", "集体舞")
_GROUP_KEYWORDS = _SHOWCASE_KEYWORDS + ("集体", "六人", "八人")


def _event_dims(name, dances, roster_n, category=""):
    """场次编排维度：{"category": 大类, "is_group": 集体项目, "is_showcase": 表演型（压轴）}。
    名称+舞种含 队列舞/团体舞/集体舞 → 表演型；含 集体/六人/八人 → 集体（人数>8 对才判表演型）。
    R174j 大类优先取项目 category 字段（设项时的类别，如 交谊舞/标准舞/拉丁舞），仅缺省时
    才按舞种关键词推断——组合项目（C组/A组/B组）的推断舞种是标准舞系，会把交谊舞/拉丁
    的组合项目误标成摩登。"""
    txt = " ".join([str(name or "")] + [str(d) for d in (dances or [])])
    explicit = any(k in txt for k in _SHOWCASE_KEYWORDS)
    is_group = explicit or any(k in txt for k in _GROUP_KEYWORDS)
    showcase = is_group and (explicit or roster_n > 8)
    cat = "其他"
    cat0 = str(category or "").strip()
    if cat0.startswith("交谊舞"):
        cat = "交谊舞"
    elif cat0.startswith("拉丁"):
        cat = "拉丁"
    elif cat0.startswith("标准舞"):
        cat = "摩登"
    if cat == "其他" and not is_group:
        for kw in sorted(_KW_CATEGORY, key=len, reverse=True):
            if kw in txt:
                cat = _KW_CATEGORY[kw]
                break
    return {"category": "集体" if is_group else cat, "is_group": is_group, "is_showcase": showcase}


def _infer_dances(project_name):
    name = str(project_name or "").replace(" ", "").replace("　", "")
    for key, dances in _COMBO_DANCES.items():
        if key in name:
            return list(dances)
    m_cat = re.search(r"(标准舞|摩登舞|交谊舞|拉丁舞|摩登|拉丁)", name)
    m_grp = re.search(r"([ABC])组", name)
    if m_cat and m_grp:
        cat = "摩登" if m_cat.group(1) == "摩登舞" else m_cat.group(1)
        dances = _GROUP_COMBO_DANCES.get((cat, m_grp.group(1) + "组"))
        if dances:
            return list(dances)
    for kw in sorted(_DANCE_KEYWORDS, key=len, reverse=True):
        if kw in name:
            return [kw]
    return ["华尔兹"]


def _project_display_names(conn, competition_id):
    """R81 项目展示名：projects 表（报项导入写入）优先（等于编号的占位名不算），回退赛程事件名（最末轮，清洗轮次字样）。"""
    pname = {r["code"]: (r["name"] or "").strip() for r in db.rows(conn.execute(
        "SELECT code, name FROM projects WHERE competition_id=?", (competition_id,)))}
    evname = {}
    for r in db.rows(conn.execute(
            "SELECT project_code, name FROM events WHERE competition_id=? ORDER BY round DESC",
            (competition_id,))):
        evname.setdefault(r["project_code"], r["name"])
    out = {}
    for code in set(list(pname.keys()) + list(evname.keys())):
        real = (pname.get(code) or "").strip()
        if real == code:   # 占位名（旧赛程导入曾以编号充名）不作为展示名
            real = ""
        out[code] = _clean_round_words(real or evname.get(code) or code)
    return out
    return out


def _numbers_table(conn, competition_id):
    """R174t 背号对照表数据：背号规则=双人项目归男生、单人项目归本人（名单数据已按此归号）。
    一号一行：持号人 + 全部搭档 + 全部报名项目；数字号在前、T 队伍号在后。"""
    pn = {r["code"]: r["name"] for r in db.rows(conn.execute(
        "SELECT code, name FROM projects WHERE competition_id=?", (competition_id,)))}
    agg = {}
    for r in db.rows(conn.execute(
            "SELECT number, name, partner, unit, project_code FROM competitors WHERE competition_id=?", (competition_id,))):
        num = str(r["number"] or "")
        if not num:
            continue
        d = agg.setdefault(num, {"num": num, "name": (r["name"] or "").strip(),
                                 "unit": (r["unit"] or "").strip(), "projects": set(), "partners": []})
        d["projects"].add(r["project_code"] or "")
        pt = (r["partner"] or "").strip()
        if pt and pt not in d["partners"]:
            d["partners"].append(pt)
    out = []
    for d in agg.values():
        projs = sorted(p for p in d["projects"] if p)
        out.append({"num": d["num"], "name": d["name"], "partners": d["partners"], "unit": d["unit"],
                    "proj_names": [pn.get(p, p) for p in projs], "proj_n": len(projs),
                    "is_team": d["num"].startswith("T")})
    out.sort(key=lambda d: (d["is_team"], int(d["num"]) if d["num"].isdigit() else 10 ** 9, d["num"]))
    return out


@app.get("/api/events/{competition_id}/exports/numbers")
async def api_numbers_export(competition_id: int, request: Request = None, format: str = "pdf"):
    """R174t 背号对照表导出：背号 ↔ 姓名/组合/单位/报名项目，发放背号现场核对用。"""
    require_admin(request)
    comp = _comp_or_404(competition_id)
    conn = db.get_db()
    rows = _numbers_table(conn, competition_id)
    if format == "csv":
        buf = io.StringIO()
        w = csv.writer(buf)
        w.writerow(["背番号", "持号人", "搭档", "单位", "报名项目数", "报名项目"])
        for d in rows:
            w.writerow([d["num"], d["name"], "、".join(d["partners"]), d["unit"],
                        d["proj_n"], "、".join(d["proj_names"])])
        return Response("\ufeff" + buf.getvalue(), media_type="text/csv; charset=utf-8",
                        headers={"Content-Disposition": 'attachment; filename="numbers-%d.csv"' % competition_id})
    from reportlab.lib.pagesizes import A4
    from reportlab.platypus import SimpleDocTemplate, Table, TableStyle, Paragraph, Spacer
    from reportlab.lib.styles import ParagraphStyle
    from reportlab.lib.enums import TA_CENTER
    from reportlab.lib import colors
    ok_font = _PdfFont.register()
    fname = "chinese" if ok_font else "Helvetica"
    buf = io.BytesIO()
    doc = SimpleDocTemplate(buf, pagesize=A4, leftMargin=40, rightMargin=40, topMargin=40, bottomMargin=34)
    ts = ParagraphStyle("T", fontName=fname, fontSize=15, alignment=TA_CENTER, spaceAfter=4)
    ss = ParagraphStyle("S", fontName=fname, fontSize=9, alignment=TA_CENTER, color="#555555", spaceAfter=8)
    cell = ParagraphStyle("C", fontName=fname, fontSize=9, leading=12)
    cell_c = ParagraphStyle("CC", fontName=fname, fontSize=10, leading=13, alignment=TA_CENTER)
    story = [Paragraph(comp["name"] + " 背号对照表", ts),
             Paragraph("共 %d 个背号 · 背号规则：男生一人一号（双人项目用男生号），女生仅单人项目有本人号 · 打印日期：%s" %
                       (len(rows), time.strftime("%Y-%m-%d")), ss),
             Spacer(1, 4)]
    data = [["背号", "持号人", "搭档", "单位", "报名项目"]]
    for d in rows:
        data.append([Paragraph(d["num"], cell_c), Paragraph(d["name"], cell),
                     Paragraph("、".join(d["partners"]) or "—", cell), Paragraph(d["unit"] or "—", cell),
                     Paragraph("、".join(d["proj_names"]) or "—", cell)])
    t = Table(data, colWidths=[40, 100, 110, 90, 175], style=TableStyle([
        ("FONTNAME", (0, 0), (-1, -1), fname), ("FONTSIZE", (0, 0), (-1, -1), 9),
        ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#efece6")),
        ("GRID", (0, 0), (-1, -1), 0.4, colors.HexColor("#c9c2b6")),
        ("TOPPADDING", (0, 0), (-1, -1), 3), ("BOTTOMPADDING", (0, 0), (-1, -1), 3),
        ("LEFTPADDING", (0, 0), (-1, -1), 5), ("RIGHTPADDING", (0, 0), (-1, -1), 5),
        ("VALIGN", (0, 0), (-1, -1), "TOP"),
    ]), repeatRows=1)
    story.append(t)
    doc.build(story)
    buf.seek(0)
    return Response(content=buf.getvalue(), media_type="application/pdf",
                    headers={"Content-Disposition": "attachment; filename=numbers-%d.pdf" % competition_id})


@app.get("/api/events/{competition_id}/exports/roster")
async def api_roster_export_pdf(competition_id: int, request: Request = None):
    """R174k 参赛名单 PDF 导出（管理页即取即用）：按项目分组的名单表
    （背号/选手/单位/搭档/搭档单位），数据即「审核通过自动编入」后的名单。全程只读。"""
    from datetime import datetime as _dt
    require_admin(request)
    comp = _comp_or_404(competition_id)
    conn = db.get_db()
    entries = db.rows(conn.execute(
        "SELECT number, project_code, name, partner, partner_unit, unit FROM competitors WHERE competition_id=? "
        "ORDER BY project_code, CAST(number AS INTEGER), number", (competition_id,)))
    names = _project_display_names(conn, competition_id)
    # R174m 双人组合男生在前：按报名性别交换显示顺序（背号归属不变）
    g_by_name = _gender_by_name(conn, competition_id)
    pg_by_name = {}

    def pair_display(r0):
        nm, pt = r0["name"] or "", r0["partner"] or ""
        gx = g_by_name.get(_reg_norm(nm), "")
        gy = g_by_name.get(_reg_norm(pt), "") or pg_by_name.get(_reg_norm(pt), "")
        nm_u, pt_u = r0["unit"] or "", r0["partner_unit"] or ""
        if gx == "女" and gy == "男":
            return pt, nm, pt_u, nm_u   # 男前女后
        return nm, pt, nm_u, pt_u
    from reportlab.lib.pagesizes import A4
    from reportlab.platypus import SimpleDocTemplate, Table, TableStyle, Paragraph, Spacer
    from reportlab.lib.styles import ParagraphStyle
    from reportlab.lib.enums import TA_CENTER, TA_LEFT
    from reportlab.lib import colors

    ok_font = _PdfFont.register()
    fname = "chinese" if ok_font else "Helvetica"
    buf = io.BytesIO()
    doc = SimpleDocTemplate(buf, pagesize=A4, leftMargin=36, rightMargin=36, topMargin=36, bottomMargin=36)
    title_style = ParagraphStyle("T", fontName=fname, fontSize=16, alignment=TA_CENTER, spaceAfter=4)
    sub_style = ParagraphStyle("S", fontName=fname, fontSize=9, alignment=TA_CENTER, color="#555555", spaceAfter=10)
    head_style = ParagraphStyle("H", fontName=fname, fontSize=12, alignment=TA_LEFT, spaceBefore=10, spaceAfter=4)

    story = [
        Paragraph("参赛名单 · " + comp["name"], title_style),
        Paragraph("截至 %s · %d 个项目 · %d 条参赛条目（审核通过自动编入）" % (
            _dt.now().strftime("%Y-%m-%d"), len({e["project_code"] for e in entries}), len(entries)), sub_style),
        Spacer(1, 6),
    ]
    by_proj = {}
    for e in entries:
        by_proj.setdefault(e["project_code"], []).append(e)
    t_style = TableStyle([
        ("FONTNAME", (0, 0), (-1, -1), fname),
        ("FONTSIZE", (0, 0), (-1, -1), 9),
        ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#efece6")),
        ("GRID", (0, 0), (-1, -1), 0.4, colors.HexColor("#c9c2b6")),
        ("TOPPADDING", (0, 0), (-1, -1), 3), ("BOTTOMPADDING", (0, 0), (-1, -1), 3),
        ("LEFTPADDING", (0, 0), (-1, -1), 6),
    ])
    for code in sorted(by_proj, key=lambda x: (len(x) > 1, x)):
        rows0 = by_proj[code]
        story.append(Paragraph("%s · %s（%d 条）" % (code, names.get(code, code), len(rows0)), head_style))
        data = [["背号", "选手（男前）", "单位", "舞伴（女后）", "舞伴单位"]]
        for r0 in rows0:
            nm, pt, nm_u, pt_u = pair_display(r0)
            data.append([r0["number"] or "", nm, nm_u, pt, pt_u])
        t = Table(data, colWidths=[46, 96, 120, 96, 130], style=t_style, repeatRows=1)
        story.append(t)
    if not entries:
        story.append(Paragraph("名单为空——报名审核通过后自动编入本名单。", normal_style))
    doc.build(story)
    buf.seek(0)
    return Response(content=buf.getvalue(), media_type="application/pdf",
                    headers={"Content-Disposition": "attachment; filename=roster-%d.pdf" % competition_id})


@app.get("/api/events/{competition_id}/exports/competitors")
async def api_competitors_export(competition_id: int, request: Request = None, format: str = "csv"):
    """R87 报名总表导出（唯一格式，可回导）：CSV/Excel 9 列（含扩展字段 选手身份/搭档身份，如 新生/老带新）/ Excel 双工作表（报名总表 + 跨单位搭档）。
    导出 → 修改 → 再导入 即覆盖更新（表头驱动解析，旧 6 列 CSV 亦兼容）。"""
    require_admin(request)
    comp = _comp_or_404(competition_id)
    conn = db.get_db()
    rows = db.rows(conn.execute(
        "SELECT number, project_code, name, partner, partner_unit, unit, role, partner_role FROM competitors "
        "WHERE competition_id=? ORDER BY project_code, CAST(number AS INTEGER), number", (competition_id,)))
    names = _project_display_names(conn, competition_id)
    # R87b 列序：身份属性紧跟对应姓名列（选手身份在选手姓名后、搭档身份在搭档姓名后）
    header = ["项目编号", "项目名称", "背番号", "选手姓名", "选手身份", "选手单位",
              "搭档姓名", "搭档身份", "搭档单位"]

    def row_cells(r):
        return [r["project_code"], names.get(r["project_code"], r["project_code"]), r["number"],
                r["name"] or "", r["role"] or "", r["unit"] or "",
                r["partner"] or "", r["partner_role"] or "", r["partner_unit"] or ""]

    if format == "xlsx":
        try:
            import openpyxl
        except ImportError:
            raise HTTPException(status_code=500, detail="服务器未安装 openpyxl，无法导出 Excel")
        wb = openpyxl.Workbook()
        ws = wb.active
        ws.title = "报名总表"
        ws.append(header)
        for r in rows:
            ws.append(row_cells(r))
        ws2 = wb.create_sheet("跨单位搭档")
        ws2.append(header)
        for r in rows:
            pu = (r["partner_unit"] or "").strip()
            if pu and pu != (r["unit"] or "").strip():
                ws2.append(row_cells(r))
        buf = io.BytesIO()
        wb.save(buf)
        from urllib.parse import quote as _q
        fname = _q("报名总表-系统导出.xlsx")
        return Response(
            content=buf.getvalue(), media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            headers={"Content-Disposition": "attachment; filename=registration-{0}.xlsx; filename*=UTF-8''{1}".format(competition_id, fname)})
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(header)
    for r in rows:
        w.writerow(row_cells(r))
    return PlainTextResponse("\ufeff" + buf.getvalue(), media_type="text/csv; charset=utf-8",
                             headers={"Content-Disposition": 'attachment; filename="competitors-{0}.csv"'.format(competition_id)})


@app.get("/api/events/{competition_id}/exports/judges")
async def api_judges_export(competition_id: int, request: Request = None):
    """R81 裁判名单导出（裁判ID,姓名,单位）——可改后回导（姓名必填，编号可自动分配）。"""
    require_admin(request)
    _comp_or_404(competition_id)
    conn = db.get_db()
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(["裁判ID", "姓名", "单位"])
    for j in db.rows(conn.execute(
            "SELECT code, name, unit FROM judges WHERE competition_id=? "
            "ORDER BY CAST(SUBSTR(code, 2) AS INTEGER), code", (competition_id,))):
        w.writerow([j["code"], j["name"] or "", j["unit"] or ""])
    return PlainTextResponse("\ufeff" + buf.getvalue(), media_type="text/csv; charset=utf-8",
                             headers={"Content-Disposition": 'attachment; filename="judges-{0}.csv"'.format(competition_id)})


# R174q 赛程时间估算（精雀口径简化版）：每舞一律 2 分钟，多舞项目按舞种数累计；
# break_minutes 挂板块首场 = 该场之前插入休息行（时长即休息分钟数）。
# 首个休息行在第一场之前 = 前面杂项（检录准备）时间；无开幕式/闭幕式环节。
# 时间纯展示估算，不落库。
_DANCE_ABBR = {"华尔兹": "W", "维也纳华尔兹": "VW", "探戈": "T", "狐步": "F", "快步": "Q",
               "恰恰": "C", "伦巴": "R", "交谊舞伦巴": "R", "桑巴": "S", "牛仔": "J", "斗牛": "P"}


def _sched_round_int(v):
    """轮次容错转 int（赛程导入允许任意字符串轮次，非数字按 1 处理）。"""
    try:
        return int(v or 1)
    except (TypeError, ValueError):
        return 1


def _sched_round_label(round_no, max_round):
    if max_round <= 1:
        return "决赛"
    if round_no == 1:
        return "预赛"
    return "半决赛" if round_no < max_round else "决赛"


def _sched_est_minutes(ndances):
    return 2 * max(1, ndances)   # R174q 每舞 2 分钟


def _sched_rows(competition_id, start_min=16 * 60):
    """赛程总表行：[{"kind": "race"/"break"/"end", seq 场次号, start 分钟, ...}]。
    场次号把休息行/结束行一起编号（参考精雀样式，第16场=休息）。"""
    conn = db.get_db()
    pn = {r["code"]: r["name"] for r in db.rows(conn.execute(
        "SELECT code, name FROM projects WHERE competition_id=?", (competition_id,)))}
    evs = db.rows(conn.execute(
        "SELECT * FROM events WHERE competition_id=? ORDER BY COALESCE(run_seq, 9999)", (competition_id,)))
    max_round = {}
    for ev in evs:
        pc = ev["project_code"] or ""
        max_round[pc] = max(max_round.get(pc, 0), _sched_round_int(ev["round"]))
    seq_of = {}   # (project_code, round) -> 场次号，用于「下一场」列
    rows, cur, seq = [], start_min, 0
    for ev in evs:
        if (ev["break_minutes"] or 0) > 0:
            seq += 1
            rows.append({"kind": "break", "seq": seq, "start": cur, "minutes": ev["break_minutes"],
                         "pre": not any(r["kind"] == "race" for r in rows)})
            cur += ev["break_minutes"]
        dances = [r["name"] for r in db.rows(conn.execute(
            "SELECT name FROM event_dances WHERE event_id=? ORDER BY ord", (ev["id"],)))]
        seq += 1
        r_no = _sched_round_int(ev["round"])
        music = "/".join(_DANCE_ABBR.get(d, str(d).replace("交谊舞", "")) for d in dances)
        rows.append({"kind": "race", "seq": seq, "start": cur, "ev": ev,
                     "proj": pn.get(ev["project_code"], ev["project_code"]),
                     "round_label": _sched_round_label(r_no, max_round.get(ev["project_code"] or "", 1)),
                     "music": music, "next": ""})
        seq_of[(ev["project_code"] or "", r_no)] = seq
        cur += _sched_est_minutes(len(dances))
    for row in rows:
        if row["kind"] == "race":
            nxt = seq_of.get((row["ev"]["project_code"] or "", _sched_round_int(row["ev"]["round"]) + 1))
            if nxt:
                row["next"] = "第%d场" % nxt
    seq += 1
    rows.append({"kind": "end", "seq": seq, "start": cur})
    return rows, cur


def _sched_hm(minutes):
    return "%02d:%02d" % (minutes // 60, minutes % 60)


def _sched_rows_startmap(competition_id, start_min=16 * 60):
    """{event_id: 开始分钟}——出场单等只按场次取开赛时间的场景复用。"""
    rows, end = _sched_rows(competition_id, start_min)
    return {r["ev"]["id"]: r["start"] for r in rows if r["kind"] == "race"}, end


@app.get("/api/events/{competition_id}/exports/sched-pdf")
async def api_sched_pdf_export(competition_id: int, request: Request = None):
    require_admin(request)
    comp = _comp_or_404(competition_id)
    rows, end_min = _sched_rows(competition_id)
    from reportlab.lib.pagesizes import A4
    from reportlab.platypus import SimpleDocTemplate, Table, TableStyle, Paragraph, Spacer
    from reportlab.lib.styles import ParagraphStyle
    from reportlab.lib.enums import TA_CENTER
    from reportlab.lib import colors
    from reportlab.pdfgen import canvas as _rcanvas
    ok_font = _PdfFont.register()
    fname = "chinese" if ok_font else "Helvetica"
    title_text = comp["name"] + " · 12月27日"
    print_day = time.strftime("%Y-%m-%d")

    class _NumberedCanvas(_rcanvas.Canvas):
        """页眉（赛事名 | 赛程总表·日期）+ 页脚（打印时间 | 第X页/共Y页），两遍绘制拿到总页数。"""
        _chrome = []

        def __init__(self, *a, **kw):
            super().__init__(*a, **kw)
            self._saved = []

        def showPage(self):
            self._saved.append(dict(self.__dict__))
            self._startPage()

        def save(self):
            total = len(self._saved)
            for st in self._saved:
                self.__dict__.update(st)
                self._draw_chrome(total)
                super().showPage()
            super().save()

        def _draw_chrome(self, total):
            self.setFont(fname, 8)
            self.setFillColor(colors.HexColor("#888888"))
            w, h = A4
            self.drawString(42, h - 26, comp["name"])
            self.drawRightString(w - 42, h - 26, "赛程总表 · 2026-12-27")
            self.drawString(42, 20, "打印日期：" + print_day)
            self.drawRightString(w - 42, 20, "第 %d 页 / 共 %d 页" % (self._pageNumber, total))

    buf = io.BytesIO()
    doc = SimpleDocTemplate(buf, pagesize=A4, leftMargin=42, rightMargin=42, topMargin=44, bottomMargin=36)
    ts = ParagraphStyle("T", fontName=fname, fontSize=15, alignment=TA_CENTER, spaceAfter=10)
    story = [Paragraph(title_text, ts)]
    ts_tbl = TableStyle([
        ("FONTNAME", (0, 0), (-1, -1), fname), ("FONTSIZE", (0, 0), (-1, -1), 9),
        ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#efece6")),
        ("GRID", (0, 0), (-1, -1), 0.6, colors.black),
        ("TOPPADDING", (0, 0), (-1, -1), 3), ("BOTTOMPADDING", (0, 0), (-1, -1), 3),
        ("LEFTPADDING", (0, 0), (-1, -1), 4), ("RIGHTPADDING", (0, 0), (-1, -1), 4),
    ])
    data = [["场次", "时间", "代码", "组别名称", "轮次", "类型", "音乐", "下一场"]]
    for row in rows:
        r_i = len(data)
        hm = _sched_hm(row["start"])
        if row["kind"] == "break":
            br_label = "※ 开场 / 检录" if row.get("pre") else "※ 休息（%d 分钟）" % row["minutes"]
            data.append(["第%d场" % row["seq"], hm, "", br_label, "", "", "", ""])
        elif row["kind"] == "end":
            data.append(["第%d场" % row["seq"], hm, "", "※ 比赛结束", "", "", "", ""])
        else:
            ev = row["ev"]
            data.append(["第%d场" % row["seq"], hm, ev["code"] or "", row["proj"], row["round_label"],
                         ev["scoring_type"] or "", row["music"], row["next"]])
            continue
        ts_tbl.add("BACKGROUND", (0, r_i), (-1, r_i), colors.HexColor("#d9d9d9"))
    t = Table(data, colWidths=[56, 44, 42, 175, 40, 44, 66, 44], style=ts_tbl, repeatRows=1)
    story.append(t)
    doc.build(story, canvasmaker=_NumberedCanvas)
    buf.seek(0)
    return Response(content=buf.getvalue(), media_type="application/pdf",
                    headers={"Content-Disposition": "attachment; filename=sched-%d.pdf" % competition_id})


@app.get("/api/public/events/{competition_id}/exports/schedule")
async def api_public_schedule_export(competition_id: int, request: Request = None, format: str = "html", unit: str = ""):
    """R70 材料生产：赛程表导出（秩序册）。全场或按单位过滤；HTML 打印友好，Markdown 供再编辑。
    公开口径：只含赛程信息（场次/项目/舞种/制式/上场名单），不含成绩。"""
    comp = _public_comp_or_404(competition_id, request)
    conn = db.get_db()
    unit = (unit or "").strip()
    evs = db.rows(conn.execute(
        "SELECT * FROM events WHERE competition_id=? ORDER BY (run_seq IS NULL), run_seq, code",
        (competition_id,)))
    # 团体分/秩序册单位归属 = 主报单位（背番号持有者的单位；跨单位搭档整对归一处）
    unit_by_number = {c["number"]: c["unit"] for c in db.rows(conn.execute(
        "SELECT number, unit FROM competitors WHERE competition_id=?", (competition_id,)))}

    def _roster_line(ev):
        name_by_number = _display_names(conn, competition_id, ev["project_code"])
        nums = [r["competitor_number"] for r in db.rows(conn.execute(
            "SELECT competitor_number FROM event_competitors WHERE event_id=? ORDER BY id", (ev["id"],)))]
        pairs = []
        for n in nums:
            if unit and unit_by_number.get(n, "") != unit:
                continue
            pairs.append("{0} {1}".format(n, name_by_number.get(n, "")))
        return "、".join(pairs) if pairs else ""

    blocks = []
    for i, ev in enumerate(evs, 1):
        line = _roster_line(ev)
        if unit and not line:
            continue   # 按单位过滤：本单位无选手的场次不列
        ev = dict(ev)
        ev["dances"] = " / ".join(dances_of(ev["id"]))   # events 表无 dances 列，取自 event_dances
        blocks.append({"seq": i, "ev": ev, "roster": line})

    if format == "markdown":
        lines = ["# {0} 赛程表{1}".format(comp["name"], (" · " + unit) if unit else ""), ""]
        for b in blocks:
            ev = b["ev"]
            lines.append("## {0}. {1}（{2} 第{3}轮 · {4} · {5}）".format(
                b["seq"], ev["name"], ev["project_code"], ev["round"], ev["dances"], ev["scoring_type"]))
            lines.append("上场名单：{0}".format(b["roster"] or "—"))
            lines.append("")
        return PlainTextResponse("\n".join(lines), media_type="text/markdown; charset=utf-8")
    elif format == "html":
        body = []
        for b in blocks:
            ev = b["ev"]
            body.append(
                "<tr><td>{0}</td><td>{1}</td><td>{2}</td><td>{3} 第{4}轮</td><td>{5}</td><td>{6}</td><td>{7}</td></tr>".format(
                    b["seq"], ev["code"], ev["name"], ev["project_code"], ev["round"],
                    ev["dances"], ev["scoring_type"], b["roster"] or "—"))
        css = ("body{font-family:sans-serif;margin:2em}"
               "table{border-collapse:collapse;width:100%}td,th{border:1px solid #999;padding:6px 10px;text-align:left}"
               "th{background:#f5f3ef}")
        html = ("<!doctype html><html><head><meta charset='utf-8'><title>" + comp["name"] + " 赛程表"
                + (" · " + unit if unit else "") + "</title><style>" + css + "</style></head><body>"
                "<h1>" + comp["name"] + " 赛程表" + (" · " + unit if unit else "") + "</h1>"
                "<table><tr><th>序</th><th>场次</th><th>名称</th><th>项目/轮次</th><th>舞种</th><th>评分制式</th><th>上场名单</th></tr>"
                + "".join(body) + "</table>"
                "<p class=\"muted\" style=\"color:#6b7280\">打印日期：" + time.strftime("%Y-%m-%d %H:%M") + " · dancetkt.com</p>"
                "</body></html>")
        return HTMLResponse(html)
    raise HTTPException(status_code=400, detail="未知格式")


@app.get("/api/public/events/{competition_id}/qr")
async def api_competition_qr(competition_id: int, request: Request = None, size: int = 8):
    """R111 赛事专属入口二维码（PNG，可张贴）：默认指向赛事首页，size 参数可调（4~16）。"""
    comp = _public_comp_or_404(competition_id, request)
    try:
        import segno
    except ImportError:
        raise HTTPException(status_code=503, detail="服务器未安装二维码生成库（segno）")
    size = max(4, min(16, size))
    # 优先用请求的 Host（公网域名），本地调试也正确
    host = request.headers.get("x-forwarded-host") or request.headers.get("host") or "dancetkt.com"
    scheme = "https" if (request.headers.get("x-forwarded-proto") == "https" or "dancetkt" in host) else "http"
    url = "{0}://{1}/competitions/{2}".format(scheme, host, competition_id)
    qr = segno.make(url, error="m")
    buf = io.BytesIO()
    qr.save(buf, kind="png", scale=size, border=2, dark="#1F2937", light=None)
    return Response(buf.getvalue(), media_type="image/png",
                    headers={"Cache-Control": "public, max-age=3600",
                             "Content-Disposition": 'inline; filename="comp-{0}-qr.png"'.format(competition_id)})


@app.get("/api/public/events/{competition_id}/qr-a4")
async def api_competition_qr_a4(competition_id: int, request: Request = None):
    """R111b 赛事二维码 A4 打印版（PDF 海报）：赛事名称/日期/地点标题 + 居中大二维码 + 扫码说明，可直接打印张贴。"""
    comp = _public_comp_or_404(competition_id, request)
    try:
        import segno
        from reportlab.lib.pagesizes import A4
        from reportlab.lib import colors as rl_colors
        from reportlab.pdfbase.pdfmetrics import stringWidth
        from reportlab.pdfgen import canvas as rl_canvas
    except ImportError:
        raise HTTPException(status_code=503, detail="服务器未安装二维码/PDF 生成库（segno/reportlab）")
    host = request.headers.get("x-forwarded-host") or request.headers.get("host") or "dancetkt.com"
    scheme = "https" if (request.headers.get("x-forwarded-proto") == "https" or "dancetkt" in host) else "http"
    url = "{0}://{1}/competitions/{2}".format(scheme, host, competition_id)

    qr = segno.make(url, error="m")
    matrix = list(qr.matrix)  # 不含静区，绘制时自行留白
    n = len(matrix)

    ok_font = _PdfFont.register()
    fname = "chinese" if ok_font else "Helvetica"
    ink = rl_colors.HexColor("#1F2937")
    sub = rl_colors.HexColor("#4B5563")
    mut = rl_colors.HexColor("#9CA3AF")

    W, H = A4
    buf = io.BytesIO()
    c = rl_canvas.Canvas(buf, pagesize=A4)
    c.setTitle("{0} · 赛事二维码".format(comp["name"] or ""))

    def fit(text, font, size, max_w):
        while size > 9 and stringWidth(text, font, size) > max_w:
            size -= 1
        return size

    max_w = W - 60
    # 顶部：引导语 + 赛事名 + 日期地点
    c.setFillColor(sub)
    c.setFont(fname, 15)
    c.drawCentredString(W / 2, H - 64, "扫码进入赛事服务")
    name = (comp["name"] or "").strip()
    c.setFillColor(ink)
    c.setFont(fname, fit(name, fname, 30, max_w))
    c.drawCentredString(W / 2, H - 108, name)
    meta = "　".join(x for x in [(comp["date"] or "").strip(), (comp["location"] or "").strip()] if x)
    if meta:
        c.setFillColor(sub)
        c.setFont(fname, fit(meta, fname, 15, max_w))
        c.drawCentredString(W / 2, H - 138, meta)
    c.setStrokeColor(rl_colors.HexColor("#E5E7EB"))
    c.setLineWidth(1)
    c.line(70, H - 156, W - 70, H - 156)

    # 居中大二维码（矢量绘制，模块化矩形，打印不失真）
    quiet = 3
    grid = n + quiet * 2
    side = 330.0  # ≈116mm
    qx = (W - side) / 2
    qy = (H - 200) - side
    mod = side / grid
    c.setFillColor(rl_colors.white)
    c.rect(qx, qy, side, side, stroke=0, fill=1)
    c.setFillColor(ink)
    for ry, row in enumerate(matrix):
        for rx, dark in enumerate(row):
            if dark:
                c.rect(qx + (rx + quiet) * mod, qy + (grid - 1 - (ry + quiet)) * mod,
                       mod + 0.15, mod + 0.15, stroke=0, fill=1)

    # 二维码下方：网址 + 功能说明
    c.setFillColor(sub)
    c.setFont(fname, 12)
    c.drawCentredString(W / 2, qy - 34, url)
    c.setFillColor(ink)
    c.setFont(fname, 17)
    c.drawCentredString(W / 2, qy - 80, "看赛程进度 · 查选手 · 查成绩")

    # 页脚
    c.setFillColor(mut)
    c.setFont(fname, 11)
    c.drawCentredString(W / 2, 74, "打印建议：A4 纵向，100% 缩放")
    c.drawCentredString(W / 2, 56, "dancetkt.com · 体育舞蹈评分系统")

    c.showPage()
    c.save()
    return Response(buf.getvalue(), media_type="application/pdf",
                    headers={"Cache-Control": "public, max-age=3600",
                             "Content-Disposition": 'inline; filename="comp-{0}-qr-a4.pdf"'.format(competition_id)})


def _partner_for_rows(rows, code):
    """场次项目码 → 该背号报名行的搭档名：优先精确码；未命中（如 P01Z 分组场次）
    回退——该背号唯一搭档直接用，否则取与场次码最长公共前缀的报名行。"""
    exact = {r["project_code"]: r for r in rows if r["project_code"]}
    if code in exact:
        return (exact[code]["partner"] or "").strip()
    if len({(r["partner"] or "").strip() for r in rows}) == 1:
        return (rows[0]["partner"] or "").strip()

    def lcp(a, b):
        n = 0
        for x, y in zip(a or "", b or ""):
            if x != y:
                break
            n += 1
        return n

    best = max(rows, key=lambda r: lcp(code, r["project_code"] or ""))
    return (best["partner"] or "").strip()


@app.get("/api/public/events/{competition_id}/lookup")
async def api_public_lookup(competition_id: int, request: Request = None, num: str = "", name: str = "", unit: str = ""):
    """按背番号或姓名查询公示信息。姓名命中多条返回 candidates 列表让前端选择；
    背番号直接命中。多舞伴/多项目：报名行按 项目+背号 取参赛组合（partner 随项目变化）。"""
    comp = _public_comp_or_404(competition_id, request)
    num = (num or "").strip()
    name = (name or "").strip()
    if not num and not name:
        raise HTTPException(status_code=400, detail="请输入背番号或姓名")
    conn = db.get_db()
    if not num and name:
        # 姓名查找三类命中：①背号选手（name 列命中）——按背号聚合，多舞伴不算同名，真同名→candidates；
        # ②无背号女生（仅 partner 列命中）——按 partner_unit 聚合，多男伴=同一人不拆分；
        # ③不同 partner_unit 的真重名女生→candidates，前端点选后按 name+unit 回查精确命中
        rows_n = db.rows(conn.execute(
            "SELECT number, project_code, name, partner, partner_unit, unit FROM competitors "
            "WHERE competition_id=? AND (name=? OR partner=?) ORDER BY CAST(number AS INTEGER), number",
            (comp["id"], name, name)))
        as_name = [r for r in rows_n if (r["name"] or "").strip() == name]
        as_partner = [r for r in rows_n
                      if (r["partner"] or "").strip() == name and (r["name"] or "").strip() != name]
        if as_name:
            by_num = {}
            for r in as_name:
                d = by_num.setdefault(r["number"], {"number": r["number"], "name": "", "unit": "", "partners": []})
                if not d["name"] and r["name"]:
                    d["name"] = r["name"]
                if not d["unit"] and r["unit"]:
                    d["unit"] = r["unit"]
                p = (r["partner"] or "").strip()
                if p and p not in d["partners"]:
                    d["partners"].append(p)
            if len(by_num) > 1:
                cands = []
                for d in by_num.values():
                    label = d["name"] or ""
                    if d["partners"]:
                        label = (label + " / " if label else "") + "、".join(d["partners"])
                    cands.append({"number": d["number"], "name": label, "unit": d["unit"] or ""})
                return {"candidates": cands}
            num = next(iter(by_num))
        elif as_partner:
            if unit.strip():
                as_partner = [r for r in as_partner if (r["partner_unit"] or "").strip() == unit.strip()]
                if not as_partner:
                    raise HTTPException(status_code=404, detail="未找到该姓名，请检查或改用背番号")
            by_unit = {}
            for r in as_partner:
                by_unit.setdefault((r["partner_unit"] or "").strip(), []).append(r)
            if len(by_unit) > 1:
                cands = []
                for u0, rs in by_unit.items():
                    ps = []
                    for pc, n in sorted({(r["project_code"], r["number"]) for r in rs}):
                        mn = next((r["name"] or "").strip() for r in rs
                                  if r["project_code"] == pc and r["number"] == n)
                        ps.append((mn + "（" + n + "）") if mn else n)
                    cands.append({"number": "", "name": name + " / " + "、".join(ps), "unit": u0})
                return {"candidates": cands}
            # 单一女生：组合档案（无背号；每场搭档=该场男伴，名次/晋级随男伴背号）
            pairs = sorted({(r["project_code"], r["number"]) for r in as_partner},
                           key=lambda t: (t[1].zfill(8), t[0]))
            pnames = _project_names(conn, comp["id"])
            male_by_pair = {(r["project_code"], r["number"]): (r["name"] or "").strip() for r in as_partner}
            # 按男伴背号全量取场次；报项码与场次码不一致（P01A → P01Z01 分组）时按前缀归属，
            # 该男伴在其他报项项目（与其他女生的 pair）的精确码场次剔除
            numbers = sorted({n for _, n in pairs})
            marks = ",".join("?" * len(numbers))
            ev_rows = db.rows(conn.execute(
                "SELECT e.id, e.code, e.name, e.project_code, e.round, e.scoring_type, e.status, e.run_seq, "
                "ec.competitor_number AS competitor_number, "
                "(SELECT group_concat(name, ' / ') FROM (SELECT name FROM event_dances WHERE event_id=e.id ORDER BY ord)) AS dances "
                "FROM event_competitors ec JOIN events e ON e.id=ec.event_id "
                "WHERE e.competition_id=? AND ec.competitor_number IN (" + marks + ") "
                "ORDER BY (e.run_seq IS NULL), e.run_seq, e.code",
                [comp["id"]] + numbers))
            male_all_codes = {}
            for n in numbers:
                male_all_codes[n] = {r["project_code"] for r in db.rows(conn.execute(
                    "SELECT DISTINCT project_code FROM competitors WHERE competition_id=? AND number=?",
                    (comp["id"], n)))}
            pairs_by_number = {}
            for pr in pairs:
                pairs_by_number.setdefault(pr[1], []).append(pr)

            def lcp(a, b):
                n = 0
                for x, y in zip(a or "", b or ""):
                    if x != y:
                        break
                    n += 1
                return n

            st_names = {"pending": "待开赛", "scoring": "评分中", "calculated": "成绩整理中", "published": "已发布"}
            schedule = []
            for ev in ev_rows:
                pair = (ev["project_code"], ev["competitor_number"])
                if pair not in male_by_pair:
                    if ev["project_code"] in male_all_codes[ev["competitor_number"]]:
                        continue  # 该男伴在其他报项项目（与其他女生的 pair）的场次——不属于当前女生
                    cps = pairs_by_number.get(ev["competitor_number"]) or []
                    if not cps:
                        continue
                    scores = sorted((lcp(ev["project_code"], pr[0]) for pr in cps), reverse=True)
                    if len(scores) > 1 and scores[0] == scores[1]:
                        continue  # 前缀并列——归属不明确，宁缺勿错
                    pair = max(cps, key=lambda pr: lcp(ev["project_code"], pr[0]))  # 分组场次按前缀归属
                adv = None
                # R133 多分场：下一轮可能有多个场次（R2A/R2B），须查全部——fetchone 单场会把
                # 另一分场的晋级者误判为未晋级（comp21: 802 案例，25 人误显）
                nxt_ids = [r["id"] for r in db.rows(conn.execute(
                    "SELECT id FROM events WHERE competition_id=? AND project_code=? AND round=?",
                    (comp["id"], ev["project_code"], ev["round"] + 1)))]
                if nxt_ids and ev["status"] == "published":
                    ph = ",".join("?" * len(nxt_ids))
                    in_next = conn.execute(
                        "SELECT 1 FROM event_competitors WHERE competitor_number=? AND event_id IN ({0})".format(ph),
                        [ev["competitor_number"]] + nxt_ids).fetchone()
                    adv = bool(in_next)
                rank = total = None
                if ev["status"] == "published":
                    res = load_results(ev["id"])
                    if res:
                        for r0 in res["overall_results"]:
                            if str(r0["competitor_number"]) == ev["competitor_number"]:
                                rank = r0["rank"]
                                total = r0.get("total_score")
                                break
                schedule.append({"run_seq": ev["run_seq"] if "run_seq" in ev.keys() else None, "code": ev["code"], "name": ev["name"], "round": ev["round"],
                                 "dance": ev["dances"], "scoring_type": ev["scoring_type"],
                                 "status": ev["status"],
                                 "status_label": st_names.get(ev["status"], ev["status"]),
                                 "advancement": adv, "rank": rank, "total_score": total,
                                 "partner": male_by_pair.get(pair, "")})
            u0 = next(iter(by_unit))
            seen_pairs = set()
            partners = []
            for pr in pairs:
                if pr in seen_pairs:
                    continue
                seen_pairs.add(pr)
                partners.append({"name": male_by_pair[pr], "number": pr[1]})
            # 摘要按（名,号）去重：同一男伴跨多项目只列一次
            uniq = {}
            for p0 in partners:
                uniq[(p0["name"], p0["number"])] = p0
            partners = sorted(uniq.values(), key=lambda p0: (p0["number"].zfill(8), p0["name"]))
            return {"number": "", "name": name, "unit": u0,
                    "projects": [pnames.get(p, p) for p in sorted({p for p, _ in pairs})],
                    "partners": partners, "schedule": schedule,
                    "note": "公示口径：仅姓名、单位、赛程状态与已发布成绩"}
        else:
            raise HTTPException(status_code=404, detail="未找到该姓名，请检查或改用背番号")

    rows = db.rows(conn.execute(
        "SELECT number, project_code, name, partner, unit FROM competitors "
        "WHERE competition_id=? AND number=? ORDER BY project_code",
        (comp["id"], num)))
    pnames = _project_names(conn, comp["id"])
    if not rows:
        raise HTTPException(status_code=404, detail="未找到该背番号")

    st_names = {"pending": "待开赛", "scoring": "评分中", "calculated": "成绩整理中", "published": "已发布"}
    pcode_by_project = {r["project_code"]: r for r in rows}

    # 选手全部场次（出场序）
    ev_rows = db.rows(conn.execute(
        "SELECT e.id, e.code, e.name, e.project_code, e.round, e.scoring_type, e.status, e.run_seq, "
        "(SELECT group_concat(name, ' / ') FROM (SELECT name FROM event_dances WHERE event_id=e.id ORDER BY ord)) AS dances "
        "FROM event_competitors ec JOIN events e ON e.id=ec.event_id "
        "WHERE e.competition_id=? AND ec.competitor_number=? "
        "ORDER BY (e.run_seq IS NULL), e.run_seq, e.code", (comp["id"], num)))

    schedule = []
    for ev in ev_rows:
        partner_disp = _partner_for_rows(rows, ev["project_code"])
        # 晋级判定：非最末轮已发布、选手在下一轮名单中
        adv = None
        # R133 多分场：下一轮全部场次一起查（fetchone 单场会误判另一分场的晋级者）
        nxt_ids = [r["id"] for r in db.rows(conn.execute(
            "SELECT id FROM events WHERE competition_id=? AND project_code=? AND round=?",
            (comp["id"], ev["project_code"], ev["round"] + 1)))]
        if nxt_ids and ev["status"] == "published":
            ph = ",".join("?" * len(nxt_ids))
            in_next = conn.execute(
                "SELECT 1 FROM event_competitors WHERE competitor_number=? AND event_id IN ({0})".format(ph),
                [num] + nxt_ids).fetchone()
            adv = bool(in_next)
        # 已发布名次
        rank = None
        total = None
        if ev["status"] == "published":
            res = load_results(ev["id"])
            if res:
                for r0 in res["overall_results"]:
                    if str(r0["competitor_number"]) == num:
                        rank = r0["rank"]
                        total = r0.get("total_score")
                        break
        schedule.append({"run_seq": ev["run_seq"] if "run_seq" in ev.keys() else None, "code": ev["code"], "name": ev["name"], "round": ev["round"],
                         "dance": ev["dances"], "scoring_type": ev["scoring_type"],
                         "status": ev["status"], "status_label": st_names.get(ev["status"], ev["status"]),
                         "advancement": adv, "rank": rank, "total_score": total,
                         # R113b 单人拆项场次（场次名含「单人」）无搭档概念，唯一搭档回退
                         # 会把双人项目的搭档误带进来 → 强制空
                         "partner": "" if "单人" in (ev["name"] or "") else partner_disp})

    projects = sorted({ev["project_code"] for ev in ev_rows})
    # 展示名：跨项目聚合（多行取第一个非空名）
    disp_name = ""
    unit = ""
    for r in rows:
        if not disp_name and r["name"]:
            disp_name = r["name"]
        if not unit and r["unit"]:
            unit = r["unit"]
    return {"number": num, "name": disp_name, "unit": unit,
            "projects": [pnames.get(p, p) for p in projects], "schedule": schedule,
            "note": "公示口径：仅姓名、单位、赛程状态与已发布成绩"}


# ------------------------------------------------------------------ SSE
@app.get("/api/events/{competition_id}/stream")
async def api_stream(competition_id: int, request: Request = None):
    _comp_or_404(competition_id)
    q = sse.bus.subscribe(competition_id)

    async def gen():
        try:
            yield "retry: 3000\n\n"
            # 连接/重连即推状态同步事件：重连客户端若错过离线期间的一次性变更，
            # 依赖此快照触发各自 refresh()（base 页不监听此事件，避免重载循环）
            yield "event: state_sync\ndata: {\"ts\": 1}\n\n"
            while True:
                if await request.is_disconnected():
                    break
                try:
                    event_type, data = await asyncio.wait_for(q.get(), timeout=15)
                    yield "event: {0}\ndata: {1}\n\n".format(event_type, data)
                except asyncio.TimeoutError:
                    yield ": keepalive\n\n"
        finally:
            sse.bus.unsubscribe(competition_id, q)   # R84：修复——此前调模块属性不存在，断开时订阅队列永不清理（每次页面软刷新泄漏一个）

    return StreamingResponse(gen(), media_type="text/event-stream",
                             headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})


# ------------------------------------------------------------------ exports & backup
@app.get("/api/events/{competition_id}/exports")
async def api_export(competition_id: int, request: Request = None, format: str = "markdown", code: str = ""):
    """成绩单导出（markdown/html）。管理员=全部已发布；主持/检录角色可下载，
    带 code 参数可导出单场（含未发布但已计算的场次，供成绩播报使用）。"""
    s = _session(request)
    if not s or s["role"] not in ("admin", "host", "marshal"):
        raise HTTPException(status_code=401, detail="需要登录")
    comp = _comp_or_404(competition_id)
    conn = db.get_db()
    code = (code or "").strip()
    if code:
        evs = db.rows(conn.execute(
            "SELECT * FROM events WHERE competition_id=? AND code=? AND status IN ('calculated','published')",
            (competition_id, code)))
        if not evs:
            raise HTTPException(status_code=404, detail="场次不存在或未完成计算")
    else:
        evs = db.rows(conn.execute(
            "SELECT * FROM events WHERE competition_id=? AND published=1 ORDER BY project_code, round, code",
            (competition_id,)))

    def _rows(res):
        out = []
        for r in res["overall_results"]:
            nm = name_by_number.get(str(r["competitor_number"]), "")
            out.append((r["rank"], r["competitor_number"], nm, r["total_score"]))
        return out

    if format == "markdown":
        lines = ["# {0} 成绩".format(comp["name"]), ""]
        for ev in evs:
            name_by_number = _display_names(conn, competition_id, ev["project_code"])
            res = load_results(ev["id"])
            if not res:
                continue
            lines.append("## {0}（{1} 第{2}轮）".format(ev["name"], ev["project_code"], ev["round"]))
            lines.append("| 名次 | 背番号 | 选手 / 队伍 | 总分 |")
            lines.append("|---|---|---|---|")
            for rank, num, nm, total in _rows(res):
                lines.append("| {0} | {1} | {2} | {3} |".format(rank, num, nm, total))
            lines.append("")
        return PlainTextResponse("\n".join(lines), media_type="text/markdown; charset=utf-8")
    elif format == "html":
        rows_html = []
        for ev in evs:
            name_by_number = _display_names(conn, competition_id, ev["project_code"])
            res = load_results(ev["id"])
            if not res:
                continue
            body = "".join("<tr><td>{0}</td><td>{1}</td><td>{2}</td><td>{3}</td></tr>".format(
                rank, num, nm, total) for rank, num, nm, total in _rows(res))
            rows_html.append("<h2>{0}（{1} 第{2}轮）</h2><table><tr><th>名次</th><th>背番号</th><th>选手 / 队伍</th><th>总分</th></tr>{3}</table>".format(
                ev["name"], ev["project_code"], ev["round"], body))
        css = ("body{font-family:sans-serif;margin:2em}"
               "table{border-collapse:collapse}td,th{border:1px solid #999;padding:4px 12px}")
        html = ("<!doctype html><html><head><meta charset='utf-8'><title>" + comp["name"] + " 成绩</title>"
                "<style>" + css + "</style>"
                "</head><body><h1>" + comp["name"] + " 成绩</h1>" + "".join(rows_html) + "</body></html>")
        return HTMLResponse(html)
    raise HTTPException(status_code=400, detail="未知格式")


@app.post("/api/backup")
async def api_backup(request: Request = None):
    require_admin(request)
    import shutil
    src = db.DEFAULT_DB
    dst = src + ".backup-{0}".format(time.strftime("%Y%m%d%H%M%S"))
    conn = db.get_db()
    conn.execute("PRAGMA wal_checkpoint(FULL)")
    shutil.copy2(src, dst)
    return {"ok": True, "path": dst}


# ------------------------------------------------------------------ startup
def _hash_pw(pw: str, salt: str = None) -> str:
    salt = salt or secrets.token_hex(8)
    h = hashlib.pbkdf2_hmac("sha256", pw.encode("utf-8"), bytes.fromhex(salt), 600_000)
    return salt + "$" + h.hex()


def _verify_pw(pw: str, stored: str) -> bool:
    try:
        salt, _ = stored.split("$", 1)
        return hmac.compare_digest(_hash_pw(pw, salt), stored)
    except ValueError:
        return False


def _actor_name(s):
    """审计操作人：账号制会话取显示名/用户名，其余回落到角色（admin 无账号表）。"""
    if not s:
        return "?"
    return s.get("display_name") or s.get("username") or s.get("role") or "?"


def _client_ip(request: Request):
    return request.client.host if request.client else "?"


def _audit(actor, action, target="", detail="", ip=""):
    """敏感操作留痕（R47）。审计失败不阻塞业务操作。"""
    try:
        db.get_db().execute(
            "INSERT INTO audit_log(actor, action, target, detail, ip) VALUES(?,?,?,?,?)",
            (str(actor)[:80], str(action)[:40], str(target)[:120], str(detail)[:300], str(ip)[:64]))
        db.get_db().commit()
    except Exception:
        pass


def _seed_default_accounts():
    """首次启动播种：host/marshal 角色至少各有一个默认账号（口令取环境变量），
    使旧部署在切换到账号制后仍可登录。管理员保持环境变量超管口令，不入表。"""
    conn = db.get_db()
    for role, username, env_key, default in (
        ("host", "host", "DSPORT_HOST_PASSWORD", "host123"),
        ("marshal", "marshal", "DSPORT_MARSHAL_PASSWORD", "marshal123"),
    ):
        if not conn.execute("SELECT 1 FROM users WHERE role=? LIMIT 1", (role,)).fetchone():
            pw = os.environ.get(env_key, default)
            conn.execute(
                "INSERT OR IGNORE INTO users(username, pw_hash, pw_plain, role, display_name) VALUES(?,?,?,?,?)",
                (username, _hash_pw(pw), pw, role,
                 "主持人（默认）" if role == "host" else "检录长（默认）"))
    conn.commit()


# ================================================================
# R43 文件分层托管：分层（tier）+ 权限（public 公开 / token 凭证 / admin 管理员）
# 上传走 API（admin 会话或层 Bearer 凭证），下载链接可直接分发。
# 文件落盘 webapp/data/files/<tier>/<filename>（data/ 已不入库不入 git）。
# ================================================================
FILES_ROOT = os.environ.get("DSPORT_FILES_DIR", os.path.join(BASE, "..", "data", "files"))
FILES_ROOT = os.path.abspath(FILES_ROOT)
MAX_UPLOAD = int(os.environ.get("DSPORT_MAX_UPLOAD_MB", "200")) * 1024 * 1024
_SLUG_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,79}$")


def _slug_ok(s: str) -> bool:
    return bool(_SLUG_RE.match(s or "")) and ".." not in s


def _tier_by_name(name: str):
    return db.rowdict(db.get_db().execute(
        "SELECT * FROM file_tiers WHERE name=?", (name,)).fetchone())


def _tier_token_ok(request: Request, tier) -> bool:
    auth = request.headers.get("authorization", "")
    if not auth.lower().startswith("bearer "):
        return False
    raw = auth[7:].strip()
    return bool(tier["token_hash"]) and _verify_pw(raw, tier["token_hash"])


def _file_write_ok(request: Request, tier) -> bool:
    s = _session(request)
    if s and s["role"] == "admin":
        return True
    return tier["perm"] in ("public", "token") and _tier_token_ok(request, tier)


@app.get("/files", response_class=HTMLResponse)
async def files_page(request: Request):
    """文件分发管理页（管理员）。"""
    require_admin(request)
    tiers = db.rows(db.get_db().execute("SELECT * FROM file_tiers ORDER BY id"))
    out = []
    for tr in tiers:
        fs = db.rows(db.get_db().execute(
            "SELECT filename, size, downloads, updated_at FROM file_objects WHERE tier_id=? ORDER BY updated_at DESC",
            (tr["id"],)))
        out.append({"tier": tr, "files": fs})
    return templates.TemplateResponse(request, "files.html",
                                      {"request": request, "tiers": out})


@app.post("/api/files/tiers")
async def files_tier_create(request: Request):
    """创建分层。body: {name, perm: public|token|admin, token?, note?}
    perm=token 时若未提供 token 则自动生成并【一次性】返回明文（服务端只存哈希）。"""
    require_admin(request)
    body = await request.json()
    name = str(body.get("name") or "").strip()
    perm = str(body.get("perm") or "public").strip()
    note = str(body.get("note") or "")[:200]
    token = str(body.get("token") or "")
    if not _slug_ok(name):
        raise HTTPException(status_code=400, detail="层名须为字母/数字/._- 开头字母或数字，≤80 字符")
    if perm not in ("public", "token", "admin"):
        raise HTTPException(status_code=400, detail="perm 须为 public/token/admin")
    if _tier_by_name(name):
        raise HTTPException(status_code=400, detail="层名已存在")
    token_hash = ""
    gen_token = ""
    if perm == "token":
        gen_token = token or secrets.token_urlsafe(18)
        if len(gen_token) < 8:
            raise HTTPException(status_code=400, detail="token 至少 8 位")
        token_hash = _hash_pw(gen_token)
    elif token:
        token_hash = _hash_pw(token)
    conn = db.get_db()
    conn.execute("INSERT INTO file_tiers(name, perm, token_hash, note) VALUES(?,?,?,?)",
                 (name, perm, token_hash, note))
    conn.commit()
    os.makedirs(os.path.join(FILES_ROOT, name), exist_ok=True)
    out = {"ok": True, "name": name, "perm": perm, "note": note}
    if gen_token:
        out["token"] = gen_token   # 仅此一次返回明文
    return out


@app.get("/api/files/tiers")
async def files_tier_list(request: Request):
    require_admin(request)
    rows = db.rows(db.get_db().execute(
        "SELECT t.id, t.name, t.perm, t.note, t.created_at, "
        " COUNT(f.id) AS files, COALESCE(SUM(f.size),0) AS bytes, "
        " COALESCE(SUM(f.downloads),0) AS downloads "
        "FROM file_tiers t LEFT JOIN file_objects f ON f.tier_id=t.id GROUP BY t.id ORDER BY t.id"))
    return {"tiers": rows}


@app.put("/api/files/tiers/{name}/token")
async def files_tier_reset_token(name: str, request: Request):
    """重置层凭证（旧凭证立即失效），返回一次性新明文。"""
    require_admin(request)
    tier = _tier_by_name(name)
    if not tier:
        raise HTTPException(status_code=404, detail="层不存在")
    new_token = secrets.token_urlsafe(18)
    db.get_db().execute("UPDATE file_tiers SET token_hash=? WHERE id=?",
                        (_hash_pw(new_token), tier["id"]))
    db.get_db().commit()
    return {"ok": True, "token": new_token}


@app.delete("/api/files/tiers/{name}")
async def files_tier_delete(name: str, request: Request):
    """删除分层及其全部文件（不可恢复）。"""
    s = require_admin(request)
    tier = _tier_by_name(name)
    if not tier:
        raise HTTPException(status_code=404, detail="层不存在")
    n_files = db.get_db().execute("SELECT COUNT(*) c FROM file_objects WHERE tier_id=?",
                                  (tier["id"],)).fetchone()["c"]
    shutil.rmtree(os.path.join(FILES_ROOT, name), ignore_errors=True)
    conn = db.get_db()
    conn.execute("DELETE FROM file_objects WHERE tier_id=?", (tier["id"],))
    conn.execute("DELETE FROM file_tiers WHERE id=?", (tier["id"],))
    conn.commit()
    _audit(_actor_name(s), "tier_delete", f"tier:{name}",
           f"perm={tier['perm']}，删除文件 {n_files} 个", _client_ip(request))
    return {"ok": True}


@app.get("/api/files/{name}")
async def files_list(name: str, request: Request):
    """列出层内文件（含可直接分发的下载链接）。凭证同上传。"""
    tier = _tier_by_name(name)
    if not tier:
        raise HTTPException(status_code=404, detail="层不存在")
    if not (_session(request) and _session(request)["role"] == "admin") and not _tier_token_ok(request, tier) \
            and tier["perm"] != "public":
        raise HTTPException(status_code=401, detail="需要管理员会话或层凭证")
    fs = db.rows(db.get_db().execute(
        "SELECT filename, size, sha256, downloads, updated_at FROM file_objects WHERE tier_id=? ORDER BY updated_at DESC",
        (tier["id"],)))
    for f in fs:
        f["url"] = f"/files/{name}/{f['filename']}" + ("?token=" + request.query_params.get("token", "") if tier["perm"] == "token" and request.query_params.get("token") else "")
    return {"tier": name, "perm": tier["perm"], "files": fs}


@app.put("/api/files/{name}/{filename:path}")
async def files_upload(name: str, filename: str, request: Request):
    """上传/覆盖文件（admin 会话或层 Bearer 凭证）。body = 文件原始字节。"""
    tier = _tier_by_name(name)
    if not tier:
        raise HTTPException(status_code=404, detail="层不存在")
    if not _slug_ok(filename):
        raise HTTPException(status_code=400, detail="文件名仅允许字母/数字/._- 且不含路径分隔符")
    if not _file_write_ok(request, tier):
        raise HTTPException(status_code=401, detail="需要管理员会话或层 Bearer 凭证")
    data = await request.body()
    if not data:
        raise HTTPException(status_code=400, detail="空文件")
    if len(data) > MAX_UPLOAD:
        raise HTTPException(status_code=413, detail=f"超过上传上限 {MAX_UPLOAD // 1024 // 1024}MB")
    tdir = os.path.join(FILES_ROOT, name)
    os.makedirs(tdir, exist_ok=True)
    fpath = os.path.join(tdir, filename)
    with open(fpath, "wb") as f:
        f.write(data)
    sha = hashlib.sha256(data).hexdigest()
    ctype = mimetypes.guess_type(filename)[0] or "application/octet-stream"
    conn = db.get_db()
    existed = conn.execute("SELECT 1 FROM file_objects WHERE tier_id=? AND filename=?",
                           (tier["id"], filename)).fetchone()
    if existed:
        conn.execute("UPDATE file_objects SET size=?, sha256=?, content_type=?, updated_at=datetime('now','localtime') "
                     "WHERE tier_id=? AND filename=?",
                     (len(data), sha, ctype, tier["id"], filename))
    else:
        conn.execute("INSERT INTO file_objects(tier_id, filename, size, sha256, content_type) VALUES(?,?,?,?,?)",
                     (tier["id"], filename, len(data), sha, ctype))
    conn.commit()
    return {"ok": True, "tier": name, "filename": filename, "size": len(data), "sha256": sha,
            "overwritten": bool(existed), "url": f"/files/{name}/{filename}"}


@app.delete("/api/files/{name}/{filename:path}")
async def files_delete(name: str, filename: str, request: Request):
    tier = _tier_by_name(name)
    if not tier:
        raise HTTPException(status_code=404, detail="层不存在")
    if not _file_write_ok(request, tier):
        raise HTTPException(status_code=401, detail="需要管理员会话或层 Bearer 凭证")
    row = db.get_db().execute("SELECT id FROM file_objects WHERE tier_id=? AND filename=?",
                              (tier["id"], filename)).fetchone()
    if not row:
        raise HTTPException(status_code=404, detail="文件不存在")
    try:
        os.remove(os.path.join(FILES_ROOT, name, filename))
    except OSError:
        pass
    db.get_db().execute("DELETE FROM file_objects WHERE tier_id=? AND filename=?", (tier["id"], filename))
    db.get_db().commit()
    # 删除者可能是层 Bearer 凭证（非账号会话），actor 回落为 token:<层名>
    _audit(_actor_name(_session(request)), "file_delete", f"tier:{name}/file:{filename}",
           "", _client_ip(request))
    return {"ok": True}


# ---- R43b /apps 静态 inline 直出：把 public 层文件作为「在线使用」入口（无 attachment）。
# 典型用途：纯前端单文件应用 + Service Worker（scope=同目录）。仅 public 层可直出；
# 只读分发（无上传、无后端执行），更新走 /files API 同名覆盖。----
_APPS_CT = {".html": "text/html; charset=utf-8", ".js": "application/javascript",
            ".css": "text/css; charset=utf-8", ".json": "application/json; charset=utf-8",
            ".svg": "image/svg+xml", ".png": "image/png", ".ico": "image/x-icon"}


APP_ALIASES = {"wuzhen": "wuzhen-release"}   # /apps/<别名> → 托管层名（方案 A 指定路径 /apps/wuzhen/）


def _apps_serve(tier_name: str, filename: str):
    tier_name = APP_ALIASES.get(tier_name, tier_name)
    tier = _tier_by_name(tier_name)
    if not tier or tier["perm"] != "public":
        raise HTTPException(status_code=404, detail="应用不存在")
    if not _slug_ok(filename):
        raise HTTPException(status_code=400, detail="非法文件名")
    row = db.get_db().execute("SELECT * FROM file_objects WHERE tier_id=? AND filename=?",
                              (tier["id"], filename)).fetchone()
    fpath = os.path.join(FILES_ROOT, tier_name, filename)
    if not row or not os.path.isfile(fpath):
        raise HTTPException(status_code=404, detail="文件不存在")
    ext = os.path.splitext(filename)[1].lower()
    resp = FileResponse(fpath, media_type=_APPS_CT.get(ext, "application/octet-stream"))
    resp.headers["Content-Disposition"] = "inline"
    resp.headers["Cache-Control"] = "no-cache"          # 更新走同名覆盖，确保拿到新版
    resp.headers["X-Content-Type-Options"] = "nosniff"
    return resp


@app.get("/apps", response_class=HTMLResponse)
async def apps_shelf(request: Request):
    """R52 应用货架：列出全部 public 托管层（在线应用 + 可下载工具）。
    新工具上传到 public 层即自动出现在此页与门户卡片，无需改代码。"""
    conn = db.get_db()
    tiers = db.rows(conn.execute(
        "SELECT * FROM file_tiers WHERE perm='public' AND name != 'release' ORDER BY id"))
    items = []
    for t in tiers:
        files = db.rows(conn.execute(
            "SELECT filename, size, updated_at FROM file_objects WHERE tier_id=? "
            "ORDER BY updated_at DESC, filename DESC", (t["id"],)))
        items.append({"tier": t, "files": files,
                      "has_index": any(f["filename"] == "index.html" for f in files)})
    return templates.TemplateResponse(request, "apps.html", {"request": request, "items": items})


@app.api_route("/apps/{tier_name}", methods=["GET", "HEAD"])
@app.api_route("/apps/{tier_name}/", methods=["GET", "HEAD"])
async def apps_index(tier_name: str, request: Request):
    return _apps_serve(tier_name, "index.html")


@app.api_route("/apps/{tier_name}/{filename:path}", methods=["GET", "HEAD"])
async def apps_file(tier_name: str, filename: str, request: Request):
    if "/" in filename:
        raise HTTPException(status_code=400, detail="仅支持单级文件名")
    return _apps_serve(tier_name, filename)


@app.api_route("/files/{name}/{filename:path}", methods=["GET", "HEAD"])
async def files_download(name: str, filename: str, request: Request):
    """分发下载（可直接分享的链接）。public 直接下载；token 层需 ?token=<凭证>；
    admin 层需管理员会话。支持 Range 断点（FileResponse 内建）。"""
    tier = _tier_by_name(name)
    if not tier:
        raise HTTPException(status_code=404, detail="层不存在")
    row = db.get_db().execute("SELECT * FROM file_objects WHERE tier_id=? AND filename=?",
                              (tier["id"], filename)).fetchone()
    if not row:
        raise HTTPException(status_code=404, detail="文件不存在")
    fpath = os.path.join(FILES_ROOT, name, filename)
    if not os.path.isfile(fpath):
        raise HTTPException(status_code=404, detail="文件已丢失，请重新上传")
    if tier["perm"] == "token":
        tok = request.query_params.get("token", "")
        auth_ok = (tok and _verify_pw(tok, tier["token_hash"])) or _tier_token_ok(request, tier)
        if not auth_ok:
            raise HTTPException(status_code=401, detail="需要下载凭证（?token=）")
    elif tier["perm"] == "admin":
        s = _session(request)
        if not s or s["role"] != "admin":
            raise HTTPException(status_code=401, detail="需要管理员登录")
    resp = FileResponse(fpath, media_type=row["content_type"], filename=filename)
    resp.headers["ETag"] = '"' + row["sha256"] + '"'
    resp.headers["Cache-Control"] = "public, max-age=300"
    if request.method == "GET":   # HEAD（探活/链接预览）不计入下载
        db.get_db().execute("UPDATE file_objects SET downloads=downloads+1 WHERE id=?", (row["id"],))
        db.get_db().commit()
    return resp


@app.on_event("startup")
async def _startup():
    db.init_db()
    _seed_default_accounts()
    db.get_db().execute(
        "DELETE FROM sessions WHERE created_at < datetime('now','localtime','-30 days')")
    db.get_db().commit()




# ------------------------------------------------------------------ R170 AI 助手（管理员侧边栏）
_ai_rl = {}          # 管理员 -> [窗口起点, 计数]


def _ai_rate_ok(actor):
    now = time.time()
    win = _ai_rl.get(actor)
    if not win or now - win[0] >= 60:
        _ai_rl[actor] = [now, 1]
        return True
    win[1] += 1
    return win[1] <= RATE_AI[0]


def _ai_competition(request: Request):
    """R171h AI 上下文严格解析：只认管理员显式进入的赛事（sessions.comp_id），
    不回落全局激活赛事——否则总管理员在赛事列表页会被误绑到某个激活赛事
    （如已封存归档的 comp21），AI 便拒绝其赛事管理请求。"""
    s = _session(request)
    if s and s.get("comp_id"):
        row = db.rowdict(db.get_db().execute(
            "SELECT * FROM competitions WHERE id=?", (s["comp_id"],)).fetchone())
        if row:
            return row
    return None


@app.get("/api/ai/bootstrap")
async def api_ai_bootstrap(request: Request):
    """AI 助手浏览器端初始化（仅管理员）：router skill + 快照的 system_prompt 与工具目录。"""
    s = require_admin(request)
    comp = _ai_competition(request)
    ca = _compadmin(request)
    is_total_admin = ca is None
    # 总管理员无激活赛事时允许对话（create-competition 剧本可用）；赛事管理员必须有绑定赛事
    if not comp and not is_total_admin:
        raise HTTPException(status_code=400, detail="无激活赛事")
    if ca and comp and ca["comp_id"] != comp["id"]:
        raise HTTPException(status_code=403, detail="赛事管理员仅可操作自己的赛事")
    from server import ai as ai_assistant
    return ai_assistant.bootstrap_payload(comp, _actor_name(s), is_total_admin)


@app.post("/api/stream")
async def api_ai_stream(request: Request):
    """LLM 流代理（仅管理员）：浏览器 pi Agent 的 streamProxy 落点，反代 llm-proxy。"""
    s = require_admin(request)
    actor = _actor_name(s)
    if not _ai_rate_ok(actor):
        raise HTTPException(status_code=429, detail="请求过于频繁，请稍后再试")
    from server import ai as ai_assistant
    if not ai_assistant.ensure_proxy():
        raise HTTPException(status_code=503, detail="AI 助手暂不可用（检查 DSPORT_AI_* 配置）")
    body = await request.body()
    if len(body) > 4 * 1024 * 1024:
        raise HTTPException(status_code=413, detail="payload 过大")
    comp = _current_competition(request)
    _audit(actor, "ai_chat", "comp:%d" % comp["id"] if comp else "no-comp",
           "stream len=%d" % len(body), _client_ip(request))
    import urllib.request as _ur

    def _relay():
        # 同步生成器：Starlette 自动放线程池迭代（上游为阻塞 ndjson 读）。
        req = _ur.Request(ai_assistant._proxy_url("/api/stream"), data=body, method="POST")
        req.add_header("Content-Type", "application/json")
        req.add_header("X-Proxy-Token", ai_assistant.proxy_token())
        try:
            with _ur.urlopen(req, timeout=300) as r:
                while True:
                    chunk = r.read(4096)
                    if not chunk:
                        break
                    yield chunk
        except Exception as e:
            yield ("data: " + json.dumps({"type": "error", "reason": "error",
                                          "errorMessage": str(e)[:200]}) + "\n").encode()

    return StreamingResponse(_relay(), media_type="text/plain; charset=utf-8",
                             headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})


@app.post("/api/ai/tool")
async def api_ai_tool(request: Request):
    """AI 工具执行（仅管理员，浏览器 Agent 回调）：comp_id 钳制，写操作统一审计。"""
    s = require_admin(request)
    if request.headers.get("x-requested-with") != "ai-assistant":
        raise HTTPException(status_code=403, detail="forbidden")
    comp = _current_competition(request)
    ca = _compadmin(request)
    is_total_admin = ca is None
    if not comp and not is_total_admin:
        raise HTTPException(status_code=400, detail="无激活赛事")
    if ca and comp and ca["comp_id"] != comp["id"]:
        raise HTTPException(status_code=403, detail="赛事管理员仅可操作自己的赛事")
    body = await request.json()
    comp = _ai_competition(request)
    from server import ai as ai_assistant
    return ai_assistant.dispatch_tool(str(body.get("name") or ""), body.get("args") or {},
                                      comp["id"] if comp else 0, _actor_name(s),
                                      audit_fn=_audit, ip=_client_ip(request),
                                      is_total_admin=is_total_admin)
