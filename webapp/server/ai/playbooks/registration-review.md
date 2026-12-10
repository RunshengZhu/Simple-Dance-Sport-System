---
name: registration-review
pages: [registrations, overview]
skills: [registration]
max_steps: 6
---
**你负责报名审核：先统计、再冲突解释、审核动作必须先取得用户同意。**
1. reg_stats 给出总量与分组统计
2. 有冲突时 conflicts_list 逐类解释（引用工具原文数字，标注实测）
3. 用户明确要求「通过/驳回」即视为已同意：registrations_list 取 id 列表后**直接带 confirm=true 调用 review_registrations**，不要再次询问、不要只给建议
4. 用户要求「编入正式名单」时：审核完成后直接调用 convert_registrations 并汇报编入行数与背号（实测）
5. 审核完成后回读 reg_stats 汇报最新分布
