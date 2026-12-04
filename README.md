> 本地环境准备见 [RUNNING.md](RUNNING.md)。当前执行环境不提供 Docker，不要先尝试 `docker compose`。

# 通航低空空域通告索引服务 (`airline_notam_index`)

面向通航运控中心飞行签派员的纯 Python 3.11 标准库后端引擎，负责低空临时限飞通告的增量分段发布、撤单回滚索引世代管理，以及按空域网格与有效时段实时检索和回执存证。

## 核心能力

- **跨时区 UTC 统一与半开时间窗**：解析混用 `Z` 与 `+08:00` / `-05:00` 偏移的通告时间并统一归算为 UTC 秒戳与 15 分钟时间桶，严格采用半开区间 `[effective_utc, expiry_utc)` 避免相接时段重复计入；对截断缺字段或高度/时间倒挂的脏报文隔离并输出原因码。
- **SQLite WAL 世代存储与乐观锁**：每次增量发布或撤单回滚写入不可变世代快照与 SHA-256 完整性摘要，强制校验 `expected_epoch` 乐观锁防止陈旧提交覆盖最新世代。
- **增量倒排分段与摘要绑定缓存**：编译空域网格、关键词与高度层倒排分段及墓碑集合；缓存签名绑定世代号、快照摘要、配置指纹与高度分桶步长，世代切换或配置更新立即失效旧缓存，并校验世代父链无环。
- **无损撤单回滚**：撤销问题批次或回退到历史世代时不涂改旧数据，而是校验历史快照哈希后生成单调递增的新回滚世代。
- **批不变有效窗判定与稳定多路航路检索**：单航线与多航线拼批评估完全隔离；融合空间网格邻近、报文词项与高度层重叠三路异构分（RRF + 秩分位数 + 位置倾向纠偏），使用减极值稳定的 `logsumexp_stable` / `softmax_stable` 计算紧迫概率，并对空命中和零正样本查询返回显式安全状态码。
- **航段化签派回执与计划版本单调登记**：按航段给出禁飞判定并写入同一份签派回执；`flight_plan_registry` 单调登记航路版本，航段改派后迟到的旧版记录即使命中通告也拒绝签成现行回执（HTTP 409）；同一版请求凭 `request_id` 幂等重试，返回首次回执不重复落账。
- **值班证据预算与航段覆盖选择**：值班席核对条数受 `evidence_budget` 限制时，检索侧先为每个禁飞航段集合覆盖至少一条依据通告（一条通告可同时说明多个航段且只占一席），剩余名额按相关度补；列不全时标出 `segments_missing_evidence` 并置 `EVIDENCE_INCOMPLETE`，绝不报成无禁飞。
- **签派回执账本与原子归档**：将每次检索的生效世代、撤单回滚来源和命中清单写入 SQLite WAL，支持原子临时文件替换导出带 SHA-256 校验的 JSON 归档。

## 快速启动

### 本地运行单元测试

```bash
PYTHONPATH=src python3 -m unittest discover -s tests -p "test_*.py" -v
```

### CLI 常用命令

```bash
# 按航线计划查询当前生效世代的低空通告
PYTHONPATH=src python3 -m airline_notam_index.console_entry search --plan-file sample_data/dispatch_flight_plans.json

# 按航段化计划查询：逐段禁飞判定 + 预算内证据选择（含 EVIDENCE_INCOMPLETE 样例）
PYTHONPATH=src python3 -m airline_notam_index.console_entry search --plan-file sample_data/dispatch_segmented_plans.json

# 航段改派：单调推进航路版本（旧版查询随后将被 409 拒绝）
PYTHONPATH=src python3 -m airline_notam_index.console_entry reassign --plan-id FP-GA-SEG-901 --version 3 --issuer ops_chief

# 发布增量通告批次（新增临时禁飞区 + 撤销既有通告）
PYTHONPATH=src python3 -m airline_notam_index.console_entry publish --batch-file sample_data/notam_delta_batch.json

# 撤销问题批次并生成递增回滚世代
PYTHONPATH=src python3 -m airline_notam_index.console_entry rollback --faulty-batch BATCH-DELTA-002 --issuer ops_chief

# 脏报文隔离、乐观锁拒写、空航路与撤单回滚综合演练
PYTHONPATH=src python3 -m airline_notam_index.console_entry dirty-drill

# 回读世代历史与签派回执，并原子导出归档 JSON
PYTHONPATH=src python3 -m airline_notam_index.console_entry receipts --limit 10 --archive

# 启动 HTTP API 服务（默认端口 18323）
PYTHONPATH=src python3 -m airline_notam_index.console_entry listen --host 0.0.0.0 --port 18323
```

### Docker Compose 启动

```bash
docker compose up --build -d
curl -s http://127.0.0.1:18323/healthz
curl -s http://127.0.0.1:18323/routes
```

## 目录结构

- `configs/`：`airspace_grid.json`（低空网格邻接图与限飞严重度权重）、`ranking_weights.json`（多路融合与 Softmax 参数）
- `docs/`：`SPEC.md`（数据契约、时间窗与数值稳定性规格）、`DEPTH.md`（功能模块与陷阱登记）
- `sample_data/`：基线通告批次、增量/撤单批次、正常签派航线计划与脏数据边界样例
- `src/airline_notam_index/`：7 个物理隔离业务子包与顶层 SQLite WAL 账本/编排/HTTP/CLI
- `tests/`：7 个模块独立单测文件与 1 个端到端工作流测试文件
