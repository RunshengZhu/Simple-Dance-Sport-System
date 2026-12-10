---
name: project-mgmt
description: 适用于设项筹备：项目的创建、修改、删除与批量生成
disable-model-invocation: true
---
项目字段口径：编号自动分配；名称唯一；参赛形式 single/double/group；舞种逗号分隔。删除仅限无报名且未开赛的项目。
批量生成（projects_batch_generate）：**一次调用生成 组别×舞种 全部组合**——groups=全部组别列表；name_tpl 必须同时含 {组别} 与 {舞种} 占位（如「{组别}{舞种}单项」），**不要把具体舞种写进模板**；dances=逗号分隔的全部舞种；pform=double 等形式。工具返回 created/skipped 以「实测」为准，勿凭记忆断言数量。
