#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""AI 侧边栏入口（纯 UI）：管理员页有浮钮与抽屉；裁判/检录端无入口。不依赖 sidecar（不点发送）。"""
import pytest
from conftest import ui_login


@pytest.fixture(scope="module")
def comp(client):
    return client.seed_comp("UI AI 侧边栏赛")


def test_admin_pages_have_ai_entry(page, client, comp):
    cid = comp["cid"]
    ui_login(page, role="admin", password="admin123")   # 总管理员走 /login
    page.goto("/events/%d/overview" % cid)
    page.goto("/events/%d/overview" % cid)
    page.wait_for_timeout(800)
    assert page.query_selector("#ai-fab"), "管理页应有 AI 浮钮"
    page.click("#ai-fab")
    page.wait_for_timeout(400)
    assert page.is_visible("#ai-drawer"), "点击浮钮应打开抽屉"
    assert "AI 助手" in page.text_content("#ai-drawer .ai-head")
    page.click('[data-act="close"]')
    page.wait_for_timeout(300)
    assert not page.is_visible("#ai-drawer.open")


def test_staff_pages_have_no_ai_entry(page, client, comp):
    cid = comp["cid"]
    ui_login(page, role="marshal", cid=cid, username="marshal", password="marshal123")
    page.goto("/staff")
    page.wait_for_timeout(800)
    assert not page.query_selector("#ai-fab"), "检录台不应有 AI 入口"
    ui_login(page, role="host", cid=cid, username="host", password="host123")
    page.goto("/staff")
    page.wait_for_timeout(800)
    assert not page.query_selector("#ai-fab"), "主持台不应有 AI 入口"


def test_ai_chat_api_requires_admin(client):
    st, _ = client.req("GET", "/api/ai/chat")
    assert st in (401, 405), "匿名不得访问 AI 端点: %s" % st
