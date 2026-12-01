# 采集、治理与停止恢复

本次修复保留 AutoGen、流式会话和现有题库结构，处理采集过程中“候选很多、入库为零、取消后阻挡下一任务”的连续故障。

- 普通治理批次由宿主冻结的真实候选清单授权，使用独立工作量账本，每个根最多200个不同工作项。动态、递归接力继续遵守原防循环上限；重复清单复用已保存回执。
- 调度/输入校验失败保留具体错误码。只有冻结清单、已提交回执、未派发状态和停止的生产者共同证明安全时，才解除来源未知标记和会话占位。未结束的handler、改变的候选、过期版本/generation和未知领域写入继续受保护。
- 云原生、Kubernetes/K8s、Docker、数据库使用规范主题、别名和支撑知识；逐题筛选和排序先于昂贵审核，目录链接转去匹配正文。明确部署主题不因应用技术词被误拒；泛“锁”不自动算数据库题。
- 原答必需策略对规则与模型路径一致。允许缺答时区分题干准入和答案验证；仅原帖答案时不自动生成补答或发布无原答题。
- 网页搜索支持搜狗与Bing的有界故障切换，失效提供方短暂冷却；验证页或未知格式不会静默当作零命中。全部搜索提供方故障时直接切换授权来源，不为网络故障付费改关键词。
- 已取消任务仍能查看成果与核对记录；遗留核对不重启任务。停止摘要保留真实来源错误和入库统计。

## 检查旧占位

预览完全只读，不初始化或迁移数据库：

```powershell
python backend/scripts/reconcile_collection_failures.py --data-root local-data/app
```

先停止API和worker、确认无活动Agent执行，再显式应用：

```powershell
python backend/scripts/reconcile_collection_failures.py --data-root local-data/app --apply --service-stopped
```

脚本先使用SQLite backup API备份，逐项验证root/revision/generation/run与冻结清单证据，仅修改运行控制记录；业务库完整行指纹必须相同。证据不足会跳过，不清空所有占位、不重置调用消耗、不改变取消事实、不启动后续任务。重复应用不会重复释放。

## 验证

```powershell
python -m pytest backend/tests -q -p no:cacheprovider
node --test backend/tests/test_agent_store.cjs
python backend/scripts/check_collection_reliability_ui.py
python backend/scripts/check_pause_resume_ui.py
python backend/scripts/check_conversation_workspace_ui.py
python backend/scripts/check_process_recovery.py
```

自动验收使用临时数据库、合成来源和模型。覆盖32个普通批次、16次动态限制、200工作项上限、无效清单、过期凭据、真实未知handler、重复核对、取消后新任务入库、SSE/刷新/手机布局。真实搜索只做有界只读检查；来源登录、限流、内容与搜索可用性仍取决于外部站点。公开版保持22项分类与空题库、空历史初始化。

本轮实际验证覆盖1069个后端用例（全量执行后修复缓存校验顺序问题并复测相关集合）；另通过前端reducer、取消阻挡者核对后新任务实际入库的桌面/手机流程、预算幂等和独立进程中断恢复。独立审查发现的问题已补红绿测试修正。公开副本专项76项通过；保留现有依赖弃用警告。
