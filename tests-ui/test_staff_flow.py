#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""检录·主持动线（纯 UI，R160 固化）：吸顶工具条（筛选计数）+ 场序轴、搜索高亮导航不塌列表、
索引条目必达（自动切筛选）、芯片点检录、主持人开赛原位翻转（不整页重载）、
SSE 收齐/发布原位变成绩卡（不重载、视口不漂移）、多场成绩同时展开、折叠摘要行、
标记已播报。对应 ci_suite 动线 B 的 UI 侧。"""
import pytest
from conftest import ui_login


@pytest.fixture(scope="module")
def comp(client):
    data = client.seed_comp("UI检录动线赛")
    return data


def test_staff_toolbar_axis_and_counts(page, client, comp):
    cid, ceid = comp["cid"], comp["ceid"]
    ui_login(page, role="marshal", cid=cid, username="marshal", password="marshal123")
    page.goto("/staff")
    page.wait_for_timeout(800)

    # 默认筛选 = 进行中（有待办时）
    active = page.get_attribute(".status-filter .sf-btn.active", "data-f")
    assert active == "need", "默认筛选应为「进行中」，实际 %s" % active

    # R160 筛选按钮带计数，且三段计数一致
    counts = page.eval_on_selector_all(
        ".status-filter .sf-n", "els => els.map(e => parseInt(e.textContent, 10) || 0)")
    total = page.eval_on_selector_all(".st-event", "els => els.length")
    assert counts[0] == total, "「全部」计数应等于场次总数: %s vs %s" % (counts, total)
    assert sum(counts[1:]) <= total

    # R160 场序轴：chip 数 = 场次数；点击 chip 跳转并闪烁
    chips = page.eval_on_selector_all("#seq-axis .ax-chip", "els => els.map(e => e.textContent.trim())")
    assert len(chips) == total, "场序轴 chip 数应等于场次数: %s vs %s" % (len(chips), total)
    page.evaluate("() => scrollTo(0, 0)")
    page.wait_for_timeout(300)
    page.click("#seq-axis .ax-chip:nth-last-child(1)")
    page.wait_for_timeout(700)
    assert page.query_selector(".st-event.flash"), "点击场序轴 chip 后目标场次应闪烁高亮"


def test_marshal_chip_checkin(page, client, comp):
    cid, ceid = comp["cid"], comp["ceid"]
    ui_login(page, role="marshal", cid=cid, username="marshal", password="marshal123")
    page.goto("/staff")
    page.wait_for_timeout(700)
    card = page.query_selector('.st-event[data-ceid="%d"]' % ceid["P01Z01-R1A"])
    assert card, "进行中视图下应能看到 R1A 场次卡"
    chip = card.query_selector(".chip.off")
    prog_before = page.text_content("#prog-%d" % ceid["P01Z01-R1A"])
    chip.click()
    page.wait_for_timeout(600)
    chip2 = page.query_selector('.st-event[data-ceid="%d"] .chip' % ceid["P01Z01-R1A"])
    assert "on" in chip2.get_attribute("class"), "点击芯片应变为已检录（绿）"
    prog_after = page.text_content("#prog-%d" % ceid["P01Z01-R1A"])
    assert prog_before != prog_after, "检录计数应就地更新（%s → %s）" % (prog_before, prog_after)


def test_search_highlight_navigate(page, client, comp):
    """R160 搜索：输入不塌列表（卡片不隐藏），匹配卡描边 + n/m 导航，回车跳转。"""
    cid, ceid = comp["cid"], comp["ceid"]
    ui_login(page, role="marshal", cid=cid, username="marshal", password="marshal123")
    page.goto("/staff")
    page.wait_for_timeout(700)
    page.evaluate("() => scrollTo(0, 0)")
    page.wait_for_timeout(200)
    shown_before = page.eval_on_selector_all(
        ".st-event", "els => els.filter(e => e.offsetParent !== null).length")
    page.fill("#staff-search", "")
    page.type("#staff-search", "平四")
    page.wait_for_timeout(600)
    shown_after = page.eval_on_selector_all(
        ".st-event", "els => els.filter(e => e.offsetParent !== null).length")
    assert shown_after == shown_before, "搜索不得隐藏卡片（旧实现边输边塌列表）: %d → %d" % (shown_before, shown_after)
    hits = page.eval_on_selector_all(".st-event.kw-hit", "els => els.length")
    assert hits >= 1, "匹配场次应有高亮描边"
    nav_text = page.text_content("#sn-pos")
    assert "场匹配" in nav_text, "应显示匹配导航: %s" % nav_text
    page.keyboard.press("Enter")
    page.wait_for_timeout(700)
    assert page.query_selector(".st-event.flash"), "回车应跳到首个匹配场次并闪烁"
    # 清除后高亮与导航消失
    page.click("#sn-clear")
    page.wait_for_timeout(400)
    assert page.is_hidden("#search-nav"), "清除后匹配导航应隐藏"


def test_host_open_and_publish_inplace(page, client, comp):
    """R160 开赛/发布不整页重载：视口原地翻转状态；成绩卡带折叠摘要；多场可同时展开。"""
    cid, ceid = comp["cid"], comp["ceid"]
    r1a = ceid["P01Z01-R1A"]
    ui_login(page, role="host", cid=cid, username="host", password="host123")
    page.goto("/staff")
    page.wait_for_timeout(800)
    page.on("dialog", lambda d: d.accept())
    page.evaluate("() => { const c=document.querySelector('.st-event[data-ceid=\"%d\"]'); c.scrollIntoView({block:'start',behavior:'instant'}); }" % r1a)
    page.wait_for_timeout(300)
    y0 = page.evaluate("() => scrollY")
    navs = []
    page.on("framenavigated", lambda f: navs.append(1))
    page.click('[data-open="%d"]' % r1a)
    page.wait_for_timeout(1600)
    card = page.query_selector('.st-event[data-ceid="%d"]' % r1a)
    assert "scoring" in card.get_attribute("data-status"), "开赛后 R1A 应为评分中"
    assert len(navs) == 0, "开赛不应整页重载（R160 原位翻转）: %d" % len(navs)
    # 切「全部」：发布后原位变出的 done 卡对当前视图可见
    page.click('.status-filter .sf-btn[data-f="all"]')
    page.wait_for_timeout(300)

    # 三裁 Mark（API）→ 发布：SSE 推送，页面不重载，原位变 done-card + 摘要行
    client.checkin_all(r1a)
    for j in ("J1", "J2", "J3"):
        client.submit_sheet(r1a, "平四", {"101": True, "102": True, "103": True, "104": True},
                            client.login_judge(j))
    client.publish(r1a)
    # 条件等待：SSE 实时推送（快路径）或 8s 无条件对账（兜底路径）任一送达即可——
    # CI runner 曾出现「SSE 已连接但命名事件不送达」，兜底对账保证最终一致
    page.wait_for_selector('.done-card[data-ceid="%d"]' % r1a, timeout=15000, state="attached")
    assert len(navs) == 0, "发布不应整页重载（R160 原位刷新）: %d" % len(navs)
    done = page.query_selector('.done-card[data-ceid="%d"]' % r1a)
    assert done, "发布后应原位变为 done-card"
    assert done.is_visible(), "原位刷新的卡应对当前视图可见"
    summary = done.query_selector(".done-sum")
    assert summary and "晋级" in summary.text_content(), "折叠摘要应显示晋级人数: %s" % (
        summary.text_content() if summary else None)
    y1 = page.evaluate("() => scrollY")
    assert abs(y1 - y0) < 600, "视口不应被抢走（y %d → %d）" % (y0, y1)
    page.wait_for_timeout(200)   # 让 flash 动画标记稳定后再继续

    # 多场同时展开（互斥手风琴已移除）
    done.query_selector(".toggle-done").click()
    page.wait_for_timeout(300)
    other_done = page.query_selector('.done-card:not([data-ceid="%d"]) .toggle-done' % r1a)
    if other_done:
        other_done.click()
        page.wait_for_timeout(300)
    open_n = page.eval_on_selector_all(
        ".done-card .done-body.open", "els => els.length")
    assert open_n >= 1
    if other_done:
        assert open_n >= 2, "应支持多场成绩同时展开（实开 %d）" % open_n

    # Mark 制预赛成绩表口径：Mark数+晋级，无名次列
    headers = page.eval_on_selector_all(
        '.done-card[data-ceid="%d"] th' % r1a, "els => els.map(e => e.textContent)")
    assert headers == ["背号", "选手 / 队伍", "Mark数", "晋级"], \
        "Mark 制预赛成绩表应显 Mark数+晋级（不显名次）: %s" % headers

    # 标记已播报（就地翻转）+ 待播报描边消失
    ann = done.query_selector(".ann-btn")
    if page.get_attribute('.status-filter .sf-btn.active', "data-f") != "done":
        pass   # 播报按钮在卡上，无需切视图
    ann.click()
    page.wait_for_timeout(600)
    assert "已播报 ✓" in done.text_content(), "标记已播报后徽章应翻转"
    assert "ann-due" not in (done.get_attribute("class") or ""), "已播报后待播报描边应消失"
def test_index_drawer_reaches_hidden_done_card(page, client, comp):
    """R160 索引条目必达：进行中视图下点已完成条目 → 自动切「全部」并定位（旧实现无反应）。"""
    cid, ceid = comp["cid"], comp["ceid"]
    # 造一场已发布的场次（host 测试可能已发布过——幂等）
    r1a = ceid["P01Z01-R1A"]
    sched = client.req("GET", "/api/public/events/%d/schedule" % cid)[1]["events"]
    st_now = next(e["status"] for e in sched if e["id"] == r1a)
    if st_now not in ("calculated", "published"):
        client.run_mark_round(r1a, ["101", "102", "103", "104"])

    ui_login(page, role="marshal", cid=cid, username="marshal", password="marshal123")
    page.goto("/staff")
    page.wait_for_timeout(800)
    assert page.get_attribute(".status-filter .sf-btn.active", "data-f") == "need"
    done_visible = page.eval_on_selector_all(
        ".done-card", "els => els.filter(e => e.offsetParent !== null).length")
    assert done_visible == 0, "进行中视图下已完成卡应被隐藏"

    page.click("#scene-index-btn")
    page.wait_for_timeout(500)
    rows = page.eval_on_selector_all(".si-row", "els => els.map(e => e.textContent.trim())")
    assert rows, "索引应列出全部场次"
    assert any("平四初赛A" in r for r in rows), "条目应为场次名称口径: %s" % rows[:3]
    assert not any("P01Z01" in r for r in rows), "条目不得露内部编号: %s" % rows[:3]
    # 点已完成组的条目 → 抽屉关、自动切「全部」、目标卡闪烁
    page.click('#scene-index-drawer .si-group:nth-child(2) .si-row')
    page.wait_for_timeout(900)
    assert page.query_selector("#scene-index-drawer") is None, "点击条目后抽屉应关闭"
    active = page.get_attribute(".status-filter .sf-btn.active", "data-f")
    assert active == "all", "点被筛选隐藏的条目应自动切「全部」: %s" % active
    assert page.query_selector(".done-card.flash"), "目标已完成场次应闪烁高亮"


