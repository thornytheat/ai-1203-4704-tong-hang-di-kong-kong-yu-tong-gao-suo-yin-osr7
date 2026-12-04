# 深度登记 · 通航低空空域通告索引服务

- 领域：AI/ML - 搜索与推荐
- 规模：精简
- 核心机制：围绕通航低空限飞通告的增量发布与撤单回滚场景，实现混用时区 UTC 统一与半开时间窗解析、SQLite WAL 乐观锁世代存储、摘要绑定缓存失效的增量倒排分段、单调新世代撤单回滚、批不变有效窗判定、数值稳定 LogSumExp/Softmax 与尺度不变多路航路检索，以及签派回执账本与原子归档。
- 使用者与场景：通航运控中心飞行签派员在航前发布/撤销临时限飞通告，并按航路网格与飞行时段实时获取可追溯、可回滚的通告检索清单。

## 功能模块

| 模块 | 使用者动作 | 入口 | 核心文件 | 测试 |
|---|---|---|---|---|
| M1 通告报文与时区解析 | 统一混用时区到 UTC、解析半开有效窗并隔离截断/倒挂脏报文 | `POST /api/v1/notams/publish` | `src/airline_notam_index/notam_parser/contracts.py` `src/airline_notam_index/notam_parser/service.py` | `tests/test_notam_parser.py` |
| M2 空域网格与世代存储 | 在 SQLite WAL 中持久化世代快照与增量差分并执行乐观锁校验 | `GET /api/v1/epochs` | `src/airline_notam_index/airspace_grid_store/contracts.py` `src/airline_notam_index/airspace_grid_store/service.py` | `tests/test_airspace_grid_store.py` |
| M3 增量倒排分段构建 | 编译网格/词项/高度层倒排分段、校验世代链无环并按摘要失效缓存 | `POST /api/v1/notams/publish` | `src/airline_notam_index/delta_segment_builder/contracts.py` `src/airline_notam_index/delta_segment_builder/service.py` | `tests/test_delta_segment_builder.py` |
| M4 世代切换与撤单回滚 | 校验历史快照哈希完整性，撤销问题批次并生成递增新回滚世代 | `POST /api/v1/epochs/rollback` | `src/airline_notam_index/epoch_rollback_ctl/contracts.py` `src/airline_notam_index/epoch_rollback_ctl/service.py` | `tests/test_epoch_rollback_ctl.py` |
| M5 航路多路检索与稳定评分 | 融合网格/词项/高度三路信号、计算稳定 Softmax 并安全处理空命中 | `POST /api/v1/corridors/search` | `src/airline_notam_index/corridor_searcher/contracts.py` `src/airline_notam_index/corridor_searcher/service.py` | `tests/test_corridor_searcher.py` |
| M6 有效时间窗批不变评估 | 按半开区间判定航段与通告重叠并确保单条与拼批结果完全一致 | `POST /api/v1/corridors/batch` | `src/airline_notam_index/window_validity_eval/contracts.py` `src/airline_notam_index/window_validity_eval/service.py` | `tests/test_window_validity_eval.py` |
| M7 签派回执账本与归档 | 持久化生效世代、撤单回滚来源与命中清单并原子导出 JSON 归档 | `POST /api/v1/receipts/archive` | `src/airline_notam_index/dispatch_receipt_log/contracts.py` `src/airline_notam_index/dispatch_receipt_log/service.py` | `tests/test_dispatch_receipt_log.py` |
| M8 航段化回执与值班证据选择 | 按航段出禁飞判定、计划版本单调登记防旧版签单、同版请求幂等、预算内航段覆盖选证据并标记缺依据航段 | `POST /api/v1/plans/reassign` `POST /api/v1/corridors/search` | `src/airline_notam_index/corridor_searcher/service.py` `src/airline_notam_index/notam_ledger.py` `src/airline_notam_index/index_orchestrator.py` | `tests/test_segmented_dispatch.py` |

## 陷阱登记

| TRAP | 现象 | 朴素实现会怎样 | 本项目处理 | 处理位置 | 测试 |
|---|---|---|---|---|---|
| TRAP-11 | 通告与飞行计划混用 `Z`、`+08:00` 与 `-05:00` 时区偏移 | 字符串比较或忽略偏移导致同一时刻落进不同时间桶 | 强制校验时区偏移并统一换算为 UTC 秒戳后再划 15 分钟时间桶 | `src/airline_notam_index/notam_parser/service.py:25` | `tests/test_notam_parser.py::TestNotamParser::test_trap11_mixed_z_and_plus08_unify_to_same_utc_and_bucket` |
| TRAP-23 | 相接限飞时段（`[00:00Z, 04:00Z)` 与 `[04:00Z, 08:00Z)`）共用边界点 | 闭区间两端都算导致边界时刻被两个时段重复命中或双计分桶 | 统一半开区间 `[start, end)` 判定与分桶枚举，右端点严格排除 | `src/airline_notam_index/window_validity_eval/service.py:20` | `tests/test_window_validity_eval.py::TestWindowValidityEval::test_trap23_adjacent_half_open_intervals_have_zero_overlap` |
| TRAP-26 | 多个签派终端并发发布增量批次，旧世代提交晚到 | 后写直接覆写最新世代，导致中间通告或撤单丢失 | SQLite `BEGIN IMMEDIATE` 事务内强制校验 `expected_epoch`，陈旧提交抛出冲突异常 | `src/airline_notam_index/airspace_grid_store/service.py:73` | `tests/test_airspace_grid_store.py::TestAirspaceGridStore::test_trap26_stale_expected_epoch_rejected_by_optimistic_lock` |
| TRAP-54 | 发布新世代、撤单回滚或调整高度分桶/配置后仍读旧分段缓存 | 线上继续命中已撤单的旧通告或错误分桶结果 | 以世代号、快照摘要、操作类型、配置指纹和分桶步长组合签名，变动即失效重建并检测父链环 | `src/airline_notam_index/delta_segment_builder/service.py:57` | `tests/test_delta_segment_builder.py::TestDeltaSegmentBuilder::test_trap54_cache_invalidates_when_epoch_advances` |
| TRAP-31 | 紧迫度 Logits 达到 `±500` 极端量级 | 直接 `math.exp(x)` 上溢 `OverflowError`/`inf` 或下溢 `0/0` 得 `NaN` | `logsumexp_stable` / `softmax_stable` 减去最大值重缩放，与高精度 `Decimal` 误差 `<1e-6` | `src/airline_notam_index/corridor_searcher/service.py:17` | `tests/test_corridor_searcher.py::TestCorridorSearcher::test_trap31_extreme_logits_logsumexp_and_softmax_match_decimal_reference` |
| TRAP-50 | 网格邻近分、词项 IDF 分与高度重叠率直接相加且未做曝光纠偏 | 量纲较大通道垄断排序，历史低曝光航路告警被压制 | 转为并列感知秩与 `[0, 1]` 分位数融合并叠加曝光去偏，单路放大 500 倍排序不变 | `src/airline_notam_index/corridor_searcher/service.py:195` | `tests/test_corridor_searcher.py::TestCorridorSearcher::test_trap50_channel_scaling_invariance_in_corridor_fusion` |
| TRAP-43 | 无人空域无命中通告或离线评估集出现零正样本 | 计算 Precision/Recall/PR-AUC/F1 出现 `0/0` 崩溃或给出虚假高分 | 返回 `EMPTY_RESULT` / `NO_POSITIVE_LABELS` 显式状态码、空集计数与安全指标值 | `src/airline_notam_index/corridor_searcher/service.py:41` | `tests/test_corridor_searcher.py::TestCorridorSearcher::test_trap43_empty_corridor_and_zero_positive_metrics_do_not_divide_by_zero` |
| TRAP-53 | 短航段与长航段飞行计划拼批查询时有效重叠分发生漂移 | 批内共享统计量导致同航线在 `batch=1` 与 `batch=N` 下结果不一致 | `evaluate_batch` 逐计划隔离计算，单条与拼批命中顺序及重叠率误差 `<1e-9` | `src/airline_notam_index/window_validity_eval/service.py:169` | `tests/test_window_validity_eval.py::TestWindowValidityEval::test_trap53_batch1_equals_mixed_duration_batch_evaluation` |
| TRAP-61 | 航段改派后旧版航路记录迟到，仍按旧航段查出通告并签发回执 | 旧版回执覆盖现行结论，签派员拿到已作废航段的禁飞依据 | `flight_plan_registry` 单调登记当前版本，低版本查询/改派抛 `StalePlanVersionError`（HTTP 409），先于回执签发且不落账 | `src/airline_notam_index/notam_ledger.py` `src/airline_notam_index/index_orchestrator.py` | `tests/test_segmented_dispatch.py::TestSegmentedDispatchOrchestrator::test_stale_plan_version_after_reassignment_is_rejected_and_not_persisted` |
| TRAP-62 | 同版签派请求超时重试，服务端重复落账生成多份回执 | 账本膨胀且同一架次出现多份互相矛盾的回执号 | 以 `(flight_plan_id, plan_version, request_id)` 幂等键查重，命中即回放首次回执并标 `idempotent_replay`，部分唯一索引兜底并发 | `src/airline_notam_index/notam_ledger.py` `src/airline_notam_index/dispatch_receipt_log/service.py` | `tests/test_segmented_dispatch.py::TestSegmentedDispatchOrchestrator::test_timeout_retry_returns_first_receipt_without_duplicate_row` |
| TRAP-63 | 值班席核对条数有限，高相关度通告挤在同一航段 | 全局 Top-N 把预算耗在单一航段，别段禁飞依据漏出回执且被误读为无禁飞 | 检索侧先贪心集合覆盖每个禁飞航段（共享通告只占一席），剩余名额按相关度补；列不全时标 `segments_missing_evidence` 并置 `EVIDENCE_INCOMPLETE` | `src/airline_notam_index/corridor_searcher/service.py` | `tests/test_segmented_dispatch.py::TestSegmentEvidenceSelection::test_clustered_relevance_does_not_starve_other_legs` |

## 对账与不变量规则

- 世代哈希守恒：撤单回滚生成的新世代与被恢复历史世代拥有完全一致的 `snapshot_digest`，且历史世代记录不可变。
- 数值精度不变量：`±500` 极端 Logits 经 `logsumexp_stable` 与 `softmax_stable` 计算无 `NaN`/`Inf`，概率和等于 `1.0` 且与 50 位 `Decimal` 基线误差 `<1e-6`。
- 批不变性：`evaluate_single` 与 `evaluate_batch` 在混长短航线输入下得分误差 `<1e-9`。
- 原子导出不变量：签派回执归档通过 `os.replace` 写入并附带 `sha256_digest`，导出目录无残留 `.tmp` 文件。
- 计划版本单调不变量：`flight_plan_registry.current_version` 只增不降；低于当前版本的查询与改派一律 409 且不产生新回执行。
- 回执幂等不变量：同一 `(flight_plan_id, plan_version, request_id)` 在账本中至多一行；重试返回的 `receipt_id` 与 `issued_utc` 恒等于首次回执。
- 证据覆盖不变量：预算充足时每个 `NO_FLY` 航段至少有一条回执通告作为依据；预算不足时缺失航段必出现在 `segments_missing_evidence` 且状态为 `EVIDENCE_INCOMPLETE`，永不在有禁飞航段时输出 `EMPTY_RESULT`。

## 已知不覆盖

- 当前版本针对二维网格+高度层低空通告索引，不包含复杂三维不规则多边形空域相交几何与 ADS-B 实时轨迹流推送。
