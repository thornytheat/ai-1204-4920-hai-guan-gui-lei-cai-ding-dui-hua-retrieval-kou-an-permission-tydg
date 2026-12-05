# 技术规范与跨模块契约（SPEC）

## 1. 系统范围与运行约束

- 运行环境：Python 3.11+ 纯标准库（零第三方包安装，支持 `linux/arm64` 与 `linux/amd64` 容器）。
- 形态：纯后端（CLI + `ThreadingHTTPServer` JSON API + SQLite WAL 持久化 + `unittest`）。
- 端口约定：容器内监听 `8000`，Compose 宿主机默认映射 `18220`。

## 2. 模块依赖拓扑（严格 DAG）

```text
M1 ruling_section_parser   (无下游模块依赖)
M2 turn_context_merger     (无下游模块依赖)
M3 port_scope_acl_gate     (仅依赖 core.ruling_wal_db)
M5 abolish_chain_resolver  (仅依赖 core.ruling_wal_db)
M4 ruling_hybrid_matcher   -> M1, M3, M5 (仅经 contracts / service 公开门面)
M6 grounding_quote_checker -> M1, M4, M5 (仅经 contracts / service 公开门面)
M7 customs_rag_ledger      -> M1, M2, M3, M4, M5, M6 (仅经 contracts / service 公开门面)
```

## 3. 跨模块状态与版本传播链路

1. **状态写入与指纹生成（M3 + M5 -> SQLite WAL）**：
   - `port_scope_acl_gate` 持久化 `port_acl_grants`，任何新增、修订或吊销都会递增 `revision` 并更新 `acl_epoch_digest`。
   - `abolish_chain_resolver` 持久化 `customs_rulings` 与 `ruling_supersession_edges`，在事务内强校验无环、同家族生效窗无重叠和乐观锁 `expected_version`，变更后即时刷新 `chain_version_digest`。
2. **前置裁剪与缓存失效（M5 + M3 -> M4）**：
   - `ruling_hybrid_matcher` 在检索打分之前调用 M5 `resolve_active_at(query_ts)` 剔除已废止/未生效裁定，再调用 M3 `prune_candidates_before_retrieval(...)` 剔除无权口岸裁定。
   - 缓存键绑定 `(chain_version_digest, acl_epoch_digest)`；任一指纹变化时清空旧缓存并递增 `cache_invalidation_count`。
   - BM25 与纯标准库稠密语义向量通过 RRF 秩融合合并，对任意正数单通道常数缩放保持严格排序不变。
3. **逐句引用核验与校准拒答（M1 + M4 + M5 -> M6）**：
   - 逐句复查每条被引用裁定在 `query_ts` 的生效状态，拦截全部已废止引用并附带现行替代编号；利用 M1 保形 Offset 映射验证引文区间 `[span_start, span_end)` 零漂移。
   - 通过温度缩放 Sigmoid 计算校准置信度，对非税则咨询、低置信度或越权指名查询输出结构化拒答。
4. **终审零泄漏门禁与台账落盘（M1..M6 -> M7）**：
   - `customs_rag_ledger` 落盘前执行二次零废止/零越权泄漏校验，计算答复单 SHA-256 防篡改签名，写入 `tariff_reply_ledger` 与 `reply_citation_audit`，支持临时文件 + `fsync` + `os.replace` 原子 JSON 导出。

## 4. SQLite WAL 核心表结构

- `port_acl_grants`：口岸关区与报关行授权，按左闭右开 `[valid_from, valid_until)` 判定时效。
- `customs_rulings`：海关预裁定主表，含 `ruling_family_key`、`port_scope`、`effective_from`、`effective_until`、`abolished_at`、`superseded_by` 与乐观锁列 `version`。
- `ruling_supersession_edges`：预裁定废止替代有向边表，保证全局无环。
- `tariff_reply_ledger` / `reply_citation_audit`：归类答复单与逐句引用偏移审计表。

## 5. HTTP JSON 路由契约

| Method | Path | 说明 |
| --- | --- | --- |
| `GET` | `/healthz` | 返回服务状态、WAL 模式与当前 ACL/废止链摘要指纹 |
| `GET` | `/routes` | 返回全部公开 HTTP JSON 路由列表 |
| `GET` | `/api/rulings` | 查询全部预裁定及 `chain_version_digest` |
| `POST` | `/api/rulings` | 注册预裁定（重叠或成环返回 `409 Conflict`） |
| `POST` | `/api/rulings/abolish` | 按 `expected_version` 原子废止并写入替代裁定（版本冲突返回 `409`） |
| `GET` | `/api/acl/grants` | 查询全部口岸 ACL 授权及 `acl_epoch_digest` |
| `POST` | `/api/acl/grants` | 注册或更新半开有效期授权（区间非法返回 `400`） |
| `POST` | `/api/consult` | 执行多轮归类咨询并落盘签名归类答复单 |
| `GET` | `/api/ledger` | 查询已落盘归类答复台账（支持 `?limit=N`） |
| `POST` | `/api/ledger/export` | 原子导出台账 JSON 文件 |
| `POST` | `/api/diagnostics/degraded` | 运行 8 类退化与边界陷阱自检套件 |
