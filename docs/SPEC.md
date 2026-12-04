# 契约与索引规格说明 (`airline_notam_index`)

## 1. 时区归一化与半开时间窗

1. **UTC 强制归一**：通告 `effective_at` / `expiry_at` 与飞行计划 `window_start` / `window_end` 必须携带明确时区偏移（`Z` 或 `±HH:MM`），缺失时区的本地裸时间直接拒绝。所有时刻在入库前转换为 UTC 整型秒戳与规范 `Z` 字符串，并按 `floor(epoch_s / (bucket_minutes * 60))` 划入 15 分钟时间桶。
2. **半开有效区间 `[start, end)`**：
   - 单时刻归属判定：`start_epoch_s <= t < end_epoch_s`；
   - 两个半开区间 `[a_start, a_end)` 与 `[b_start, b_end)` 的交集时长为 `max(0, min(a_end, b_end) - max(a_start, b_start))`；
   - 相邻衔接时段（如 `[00:00Z, 04:00Z)` 与 `[04:00Z, 08:00Z)`）在 `04:00Z` 处零重叠且不遗漏。
3. **脏数据隔离**：缺网格、非标准网格编码（`^G\d{2}[NS]-\d{3}[EW]-L\d{2}$`）、高度倒挂（`upper_m <= lower_m` 或超过 3000m）、空摘要或时间窗倒挂的报文移入 `quarantined` 列表并附完整原因码，不阻塞同批合法报文入库。

## 2. 世代账本、乐观锁与单调撤单回滚

1. **不可变世代快照**：`index_epochs`、`epoch_delta_items`、`epoch_active_snapshot` 在 SQLite WAL 模式下按 `epoch_id = 1, 2, 3, ...` 单调递增写入；每个世代附带规范排序后活动通告集的 SHA-256 `snapshot_digest`。
2. **乐观锁防覆写**：增量发布与撤单回滚必须在 `BEGIN IMMEDIATE` 事务中验证 `MAX(epoch_id) == expected_epoch`；落后提交立即回滚事务并抛出 `StaleEpochWriteError`（HTTP `409 Conflict`）。
3. **撤单回滚规则**：回滚某批增量或回退到历史 `target_epoch_id` 时，先对历史快照重新计算 SHA-256 核验未遭篡改，随后将目标快照与当前世代的差分记入新世代（`epoch_id = head + 1`，`operation_kind = ROLLBACK_EPOCH`），保留完整历史审计轨迹。

## 3. 倒排分段缓存与多路检索数学定义

1. **缓存失效签名**：
   `cache_signature = sha256(f"ep={epoch_id}|snap={snapshot_digest}|op={operation_kind}|cfg={config_fingerprint}|alt_step={alt_step_m}")[:24]`
   同时校验世代 `parent_epoch` 指针构成无环链（DAG），任意环指针抛出 `SegmentChainCycleError`。
2. **批不变评估**：`WindowValidityEvaluator.evaluate_batch` 对批内每条航线独立执行窗口与高度交集计算，严禁共享跨计划归一化统计量，`batch=1` 与 `batch=N` 最大绝对误差 `< 1e-9`。
3. **尺度不变多路融合**：空间网格邻近分、报文词项 IDF 分、高度层重叠率分别转为并列感知 1-based 秩 `r_c` 和 `[0, 1]` 分位数 `q_c`，按 `rrf_mix` 与 `quant_mix` 加权融合，并叠加严重度系数与曝光位置去偏因子；放大任一通道正倍数不改变融合排序。
4. **数值稳定 LogSumExp / Softmax**：
   - `logsumexp_stable(x) = m + ln(Σ exp(x_i - m))`，其中 `m = max(x)`；
   - `softmax_stable(x)_i = exp(x_i - logsumexp_stable(x))`；
   - 在 `±500` 极端 Logits 下零 `NaN`/`Inf`，与 50 位精度 `Decimal` 参考值最大绝对误差 `< 1e-6`。
5. **空结果与失衡安全语义**：当有效时间窗或空间/词项通道无命中时，返回 `status_code = "EMPTY_RESULT"` 与诊断码；离线评估函数 `evaluate_retrieval_metrics_safe` 对零正样本或零命中返回明确状态码及 `None`/`0.0`，杜绝 `0/0` 异常。

## 4. 航段化签派回执、版本单调与证据预算

1. **按航段出据**：飞行计划可携带 `segments` 航段数组（每段独立 `corridor_grids` / 高度层 / 半开时间窗 / 关键词，缺省继承计划级字段）；未声明时由计划级字段合成单一隐式航段 `LEG-1`。每个航段独立执行有效窗判定与多路检索（保持 TRAP-53 批不变性），全部航段判定写入同一份签派回执的 `segment_verdicts`。
2. **计划版本单调登记**：`flight_plan_registry` 按 `flight_plan_id` 登记当前航路版本。首次查询自动登记；更高版本（航段改派 `POST /api/v1/plans/reassign` 或查询内联携带）单调推进；等版本为幂等空操作；**更低版本是迟到的旧版航路记录**，抛出 `StalePlanVersionError`（HTTP `409 stale_plan_version`），即使检索已命中通告也绝不签成现行回执、不落账。过期检查先于回执签发，且优先于幂等重放。
3. **同版请求幂等**：携带 `request_id` 的签派请求以 `(flight_plan_id, plan_version, request_id)` 为幂等键（部分唯一索引约束）。超时重试命中既有记录时返回**首次回执**并标记 `idempotent_replay = true`，不重复落账；无 `request_id` 的请求保持逐次新签。
4. **值班证据预算与航段覆盖**：`evidence_budget`（缺省取 `default_evidence_budget` 配置）限制每份回执列出的通告条数。检索侧 `select_segment_evidence` 先做航段集合覆盖——每条约选通告最大化新覆盖的禁飞航段数（同分按融合分与通告号字典序定序，一条通告可同时说明多个航段且只占一个预算名额），剩余名额再按全局相关度补充。预算不足时，未被覆盖的禁飞航段列入 `segments_missing_evidence`，回执状态为 `EVIDENCE_INCOMPLETE`（诊断码 `EVIDENCE_BUDGET_EXHAUSTED`），**绝不报成 `EMPTY_RESULT` 无禁飞**；仅当全部航段均无命中时才为 `EMPTY_RESULT`。
