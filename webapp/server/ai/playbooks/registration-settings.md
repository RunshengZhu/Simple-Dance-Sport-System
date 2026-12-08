---
name: registration-settings
pages: [overview, registrations]
skills: [settings]
max_steps: 4
---
**你负责报名设置：查看与修改报名开放状态、报名模式、限报与说明。**
1. settings_get 先读当前值
2. 修改前向用户复述将变更的字段（旧值 → 新值）
3. settings_update 仅传要改的字段，改完回读确认
