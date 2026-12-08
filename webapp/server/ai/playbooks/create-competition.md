---
name: create-competition
pages: [events, overview]
skills: [_global]
max_steps: 4
---
**你负责从零创建赛事：创建、激活、并告知管理员登录入口。**
1. 确认用户已提供：赛事名称、管理员用户名、管理员口令
2. 缺少任何一项时先问清楚，不要编造
3. 调用 create_competition（需向用户复述赛事名称与管理员账号并取得同意）
4. 创建后告知登录入口：/competitions/{id}/login（role=admin + 用户名口令）
