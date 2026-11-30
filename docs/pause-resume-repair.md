# Agent 暂停与恢复

本次保留现有流式会话界面和 AutoGen 运行体系。

- 继续前由宿主检查任务版本、授权、执行占用、未知写入和下一步所需预算。未通过返回 409，不创建空运行或重复总结。
- 模型/工具调用次数和 Token/费用预算分别显示。调用次数不等于模型账户余额，也不等于服务商账单。
- 已安全停止的任务释放会话执行名额，保留任务进度和所有消耗。在途请求或未知写入仍阻挡其他任务。
- “仅保存额度”不开始执行；“确认追加并继续”顺序完成幂等追加和幂等恢复。追加成功但恢复失败时，余额仍然保留。
- 历史事件不能覆盖当前服务端动作状态。刷新和 SSE 回放不会自动重新发送采集请求。
- 逐题过滤明确无关内容；待审、拒绝、重复或低置信度的采集候选不调用答案编辑角色。已准入题目的缺答仍在原有总预算内处理。
- 新任务的预算建议在确认前展示，模型调用上限有界，单来源审核和治理阶段另有软配额；旧任务不因升级、改范围或恢复而获得新额度。
- 已进入确定性汇总阶段的任务可以在零模型预算时结束。新任务使用纯规则采集时不要求必须有模型消耗。

## 检查和修复旧占位

先停止 API 与 worker，并核对没有活动 Agent 执行。预览不会创建、迁移或修改数据库：

```powershell
python backend/scripts/reconcile_paused_slots.py --data-root local-data/app
```

确认预览和停机状态后显式应用：

```powershell
python backend/scripts/reconcile_paused_slots.py --data-root local-data/app --apply --service-stopped
```

脚本先使用 SQLite backup API 备份，再逐项核对任务版本、generation、已结束运行、角色状态和领域回执，只释放证据完备的占位。未结束的运行、未知写入及证据不足的根会跳过。不会取消任务、追加额度、采集题目、改写旧消息或修改正式题库；重复应用不会重复释放。

进程中断留下的未知写入须通过页面“额度、来源与核对记录”中的核对入口处理。服务端只能读取可信业务回执，不接受客户端提供的“已完成”证明。

## 验证

```powershell
python -m pytest backend/tests -q -p no:cacheprovider
node --test backend/tests/test_agent_store.cjs
python backend/scripts/check_pause_resume_ui.py
python backend/scripts/check_conversation_workspace_ui.py
python backend/scripts/check_process_recovery.py
```

浏览器验收依赖 Playwright 和本机 Edge。测试使用临时数据库和合成模型/来源，不发起真实付费采集。公开版本仍以空题库和保留分类初始化，不携带个人题目、会话或模型配置。

一次固定响应的合成对照中，20 条混合候选在修复前后均产生 4 道正式题；合成模型请求由 38 次降至 2 次，编辑请求由 16 次降至 0 次。该结果只验证此批次的无效调用减少，不代表真实来源的成功率或服务商费用。

本次验证覆盖 1031 项后端用例：全量运行后修复 1 项调度回归并复测通过；无剩余失败或跳过。另通过前端 reducer、桌面/手机浏览器验收和独立进程重启验收。保留现有依赖弃用警告。
