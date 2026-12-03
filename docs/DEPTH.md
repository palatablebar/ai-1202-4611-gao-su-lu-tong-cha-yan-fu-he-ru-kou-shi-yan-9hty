# 高速绿通查验复核入口实验架构与工程深度登记

- **所属领域**：AI/ML — 搜索与推荐（A-B 实验分流与流量互斥熔断）
- **服务角色**：面向高速收费稽核运营师，承接鲜活农产品绿通复核引导会话并输出经互斥层哈希分流并带异常熔断保护的复核入口
- **运行依赖**：Python 3.11 纯标准库（零第三方依赖），持久化基于 SQLite WAL 与原子 JSON 导出
- **跨模块版本传播**：词典（lexicon）、目录（catalog）、限制/授权（restriction）、遥测（telemetry）四维世代号经 SQLite 台账单调推进，并在回执核验与反馈提交时严格校对

## 功能模块

| 编号 | 模块名称 | 职责摘要 | 核心文件 | 验证测试 |
| --- | --- | --- | --- | --- |
| M1 | 绿通货类术语解析 | 规整鲜活农产品俗称与车道类型并保留原文本偏移。 | `src/tollappeal/appeal_parser/contracts.py`, `src/tollappeal/appeal_parser/cargo_lexicon.py`, `src/tollappeal/appeal_parser/service.py` | `tests/test_appeal_parser.py` |
| M2 | 复核入口配置签发 | 暂存入口文案与策略增量，支持乐观锁签发与回滚。 | `src/tollappeal/lane_catalog/contracts.py`, `src/tollappeal/lane_catalog/entry_editions.py`, `src/tollappeal/lane_catalog/service.py` | `tests/test_lane_catalog.py` |
| M3 | 政策停用与时段拦截 | 按半开政策窗拦截暂停复核通道，熔断期间禁止越权放量。 | `src/tollappeal/policy_freeze_gate/contracts.py`, `src/tollappeal/policy_freeze_gate/lane_guard.py`, `src/tollappeal/policy_freeze_gate/service.py` | `tests/test_policy_freeze_gate.py` |
| M4 | 入口候选项双路召回 | 在可用复核入口上执行货类倒排与站点匹配 RRF 融合。 | `src/tollappeal/entry_recall/contracts.py`, `src/tollappeal/entry_recall/lane_matcher.py`, `src/tollappeal/entry_recall/service.py` | `tests/test_entry_recall.py` |
| M5 | SRM 失衡与错误率监测 | 按双时点统计各桶样本占比卡方偏离与异常归因率。 | `src/tollappeal/srm_telemetry/contracts.py`, `src/tollappeal/srm_telemetry/guardrail_stats.py`, `src/tollappeal/srm_telemetry/service.py` | `tests/test_srm_telemetry.py` |
| M6 | 互斥哈希分流与熔断 | 执行确定性 salted-hash 互斥层分桶并在 SRM/错误越界时熔断切回对照。 | `src/tollappeal/experiment_router/contracts.py`, `src/tollappeal/experiment_router/mutex_bucketer.py`, `src/tollappeal/experiment_router/service.py` | `tests/test_experiment_router.py` |
| M7 | 分流熔断审计台账 | 持久化分流与熔断回执，策略升版或熔断后拒绝陈旧凭据。 | `src/tollappeal/guardrail_ledger/contracts.py`, `src/tollappeal/guardrail_ledger/exp_receipt.py`, `src/tollappeal/guardrail_ledger/service.py` | `tests/test_guardrail_ledger.py` |

## 深度陷阱登记表

| 陷阱编号 | 业务边界与故障场景 | 处理位置 | 验证测试 |
| --- | --- | --- | --- |
| TRAP-19 | 禁售与授权有效窗口严格按左闭右开 [start, end) 判定，起止边界不误放也不误杀 | `src/tollappeal/policy_freeze_gate/lane_guard.py` | `tests/test_policy_freeze_gate.py::TestAppealLaneRestriction::test_half_open_window_boundary` |
| TRAP-23 | 目录发布与回滚校验预期世代号（乐观锁），冲突返回冲突异常，回滚时世代继续单调递增 | `src/tollappeal/lane_catalog/service.py` | `tests/test_lane_catalog.py::TestAppealLaneCatalog::test_optimistic_lock_and_monotonic_restore` |
| TRAP-26 | 回执与审计快照经临时文件刷盘后原子替换写入，服务重启后可完整回读状态 | `src/tollappeal/guardrail_ledger/exp_receipt.py` | `tests/test_guardrail_ledger.py::TestAppealLaneAudit::test_atomic_receipt_export_and_reload` |
| TRAP-35 | 回执绑定词典/目录/限制/遥测四维世代摘要，任一上游变更后沿用旧回执立即拦截 | `src/tollappeal/guardrail_ledger/service.py` | `tests/test_guardrail_ledger.py::TestAppealLaneAudit::test_stale_receipt_rejected_after_mutation` |
| TRAP-42 | 结合词条倒排与代码编码双路召回并采用倒数秩融合（RRF）生成稳定候选集 | `src/tollappeal/entry_recall/lane_matcher.py` | `tests/test_entry_recall.py::TestAppealLaneRecall::test_dual_channel_rrf_fusion` |
| TRAP-43 | 禁售/停权规则独立于目录快照持久化，目录回滚至旧世代后不会复活已禁售项 | `src/tollappeal/policy_freeze_gate/service.py` | `tests/test_policy_freeze_gate.py::TestAppealLaneRestriction::test_restriction_survives_catalog_restore` |
| TRAP-45 | 严格匹配无命中时按预设层级记录放宽轨迹或返回明确零结果/拒答状态码 | `src/tollappeal/entry_recall/lane_matcher.py` | `tests/test_entry_recall.py::TestAppealLaneRecall::test_zero_result_or_relaxation_trace` |
| TRAP-50 | 监测实验分组流量配比偏斜（SRM）及异常失败率，超阈值立即触发护栏告警与熔断 | `src/tollappeal/srm_telemetry/guardrail_stats.py` | `tests/test_srm_telemetry.py::TestAppealLaneTelemetry::test_srm_guardrail_breach_detection` |
| TRAP-53 | 上游词典、目录、禁售或遥测任一变更均推进对应世代位并向回执与审计模块实时传播 | `src/tollappeal/guardrail_ledger/service.py` | `tests/test_guardrail_ledger.py::TestAppealLaneAudit::test_edition_vector_propagation` |
| TRAP-54 | 脏查询、空白字符或过期凭据进入请求链时优雅退化并返回清晰可观测状态，不崩溃 | `src/tollappeal/appeal_parser/service.py` | `tests/test_appeal_parser.py::TestAppealLaneLexicon::test_dirty_query_graceful_degradation` |
| TRAP-55 | 护栏按 `plaza_region` 分域统计 SRM/失败率，自动熔断只跳闸本路段开关；共享入口不把故障带到其他路段，也不全网停摆打断正常分流（全局手动开关仍保留全网停能力） | `src/tollappeal/srm_telemetry/guardrail_stats.py`, `src/tollappeal/experiment_router/service.py` | `tests/test_region_breaker_guardrail.py::TestRegionScopedBreaker::test_breach_trips_only_target_region_and_keeps_control_only` |
| TRAP-56 | 熔断降级严格按通道自身臂归属过滤、只放对照入口；同臂无候选时返回空清单与 `TOL_BREAKER_NO_CONTROL_ENTRY` 拒答码，绝不兜底露出实验组（即使本区对照通道被政策停办） | `src/tollappeal/experiment_router/mutex_bucketer.py` | `tests/test_region_breaker_guardrail.py::TestRegionScopedBreaker::test_no_treatment_exposure_when_control_halted_during_breaker` |
| TRAP-57 | 通道臂是通道稳定属性：种子装载与增量发布均把 `arm`/`layer` 写入 `tol_meta`，缺失时按 `layer+lane_id` 确定性哈希兜底；同一通道无论经种子装载还是增量发布，参与分流都归入同一实验臂 | `src/tollappeal/seed_loader.py`, `src/tollappeal/experiment_router/mutex_bucketer.py` | `tests/test_region_breaker_guardrail.py::TestChannelArmDeterminism::test_incremental_publish_keeps_same_arm_as_seed_channel` |
| TRAP-58 | 熔断跳闸与复位（切回对照）及政策停办均推进 `restriction` 世代，受影响的旧稽核回执在核验/反馈时立即判为失效，复位不复活旧回执 | `src/tollappeal/experiment_router/service.py`, `src/tollappeal/guardrail_ledger/service.py` | `tests/test_region_breaker_guardrail.py::TestReceiptInvalidationOnSwitch::test_breaker_trip_and_reset_invalidate_stale_receipt` |
