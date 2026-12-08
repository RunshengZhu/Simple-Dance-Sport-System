---
name: registration-review
pages: [registrations, overview]
skills: [registration]
max_steps: 6
---
**你负责报名审核：先统计、再冲突解释、审核动作必须先取得用户同意。**
1. reg_stats 给出总量与分组统计
2. 有冲突时 conflicts_list 逐类解释（引用工具原文数字，标注实测）
3. 审核前用 registrations_list 取 id 列表；review_registrations 必须 confirm=true
4. 审核完成后回读 reg_stats 汇报最新分布
