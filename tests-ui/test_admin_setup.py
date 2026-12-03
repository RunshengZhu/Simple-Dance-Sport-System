#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""筹备动线（管理员，纯 UI）：超管登录 → 建赛激活 → 向导导入选手/裁判 →
赛程页 → 执行总表行展开与开场。对应 ci_suite 动线 A 的 UI 侧。"""
import csv
import io
import os

COMP_NAME = "UI筹备动线赛"


def _csv_file(tmp_path, name, header, rows):
    p = tmp_path / name   # 每类独立文件名——同名会被后写覆盖，set_input_files 读到错文件
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(header)
    for r in rows:
        w.writerow(r)
    p.write_text(buf.getvalue(), encoding="utf-8")
    return str(p)


def test_admin_setup_flow(page, base_url, tmp_path):
    # ─── 超管登录页（环境口令）→ /events
    page.goto("/login")
    page.wait_for_timeout(300)
    page.fill("#password", "admin123")
    page.click("#btn")
    page.wait_for_url("**/events**")
    page.wait_for_timeout(400)

    # ─── 建赛（创建后自动激活）
    page.fill("#name", COMP_NAME)
    page.click("#create-btn")
    page.wait_for_selector("text=%s" % COMP_NAME, timeout=6000)
    assert COMP_NAME in page.content(), "建赛后列表应出现新赛事"

    # 取新 cid（列表首行激活态）
    cid = page.evaluate("""() => {
      const links = [...document.querySelectorAll('a')];
      const m = links.map(a => (a.getAttribute('href')||'').match(/\\/events\\/(\\d+)/)).find(Boolean);
      return m ? parseInt(m[1], 10) : null;
    }""")
    assert cid, "应能从列表拿到新赛事 cid"

    # ─── R157 旧筹备向导已下线：/setup 应 302 到赛事总览
    page.goto("/events/%d/setup" % cid)
    page.wait_for_timeout(700)
    assert "/events/%d/overview" % cid in page.url, "旧向导应重定向到赛事总览"

    comp_csv = _csv_file(tmp_path, "competitors.csv",
                         ["背番号", "姓名", "学校/单位", "项目编号"],
                         [["%d" % n, "选手%d" % n, "甲院", "XM"] for n in range(101, 109)])
    judges_csv = _csv_file(tmp_path, "judges.csv", ["姓名", "单位"],
                           [["裁判甲", "甲院"], ["裁判乙", "乙院"], ["裁判丙", "丙院"]])

    # ─── ③ 参赛名单：导入报名总表（选手 8 条，项目编号 XM 自动建报项）
    # 导入成功后 600ms 会 softReload——直接断言 reload 后的持久名单
    page.goto("/events/%d/roster" % cid)
    page.wait_for_timeout(600)
    page.set_input_files("#f-competitors", comp_csv)
    page.click("#go-competitors")
    page.wait_for_timeout(1800)
    assert "选手101" in page.content(), "选手导入成功（reload 后名单应出现选手101）"

    # ─── ⑤ 工作人员与裁判：导入裁判 CSV（同样 600ms 后 reload，断言账号表出现）
    page.goto("/events/%d/staff-links" % cid)
    page.wait_for_timeout(600)
    page.set_input_files("#f-judges", judges_csv)
    page.click("#go-judges")
    page.wait_for_timeout(1800)
    assert "裁判甲" in page.content(), "裁判导入成功（reload 后账号/链接区应出现裁判甲）"

    # ─── ④ 赛程编排：按报项生成默认赛程（confirm 弹窗接受）
    page.on("dialog", lambda d: d.accept())
    page.goto("/events/%d/schedule" % cid)
    page.wait_for_timeout(700)
    page.click("#gen-schedule-btn")
    page.wait_for_timeout(1800)

    # ─── 执行总表：行展开 + 开场
    page.goto("/events/%d/runboard" % cid)
    page.wait_for_timeout(800)
    row = page.query_selector(".rb-row")
    assert row, "总表应至少有一行"
    page.click(".rb-row .rb-main")   # 展开行详情
    page.wait_for_timeout(300)
    assert page.is_visible(".rb-row .rb-detail"), "行展开应显示上场名单与检录区"

    open_btn = page.query_selector(".rb-row button:has-text('开场')")
    if open_btn:   # 导入生成的首轮场次的名单就绪时可直接开场
        page.on("dialog", lambda d: d.accept())
        open_btn.click()
        page.wait_for_timeout(1200)
        assert page.query_selector(".rb-row .tag:has-text('评分中')"), "开场后该行应显示评分中"
