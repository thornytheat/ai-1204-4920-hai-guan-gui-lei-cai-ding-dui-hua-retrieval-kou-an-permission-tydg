# 系统设计文档 · 海关归类裁定对话检索与口岸权限废止版本失效（`tariff_rag_engine`）

## 1. 系统定位与架构概览

- 项目名称：`tariff_rag_engine`（海关归类裁定对话检索与口岸权限废止版本失效）
- 领域：AI/ML - 搜索与推荐
- 形态：纯后端（CLI + ThreadingHTTPServer HTTP API + SQLite WAL + unittest）
- 依赖约束：Python 3.11 零第三方依赖（纯标准库）
- **业务对象与输出**：对象：报关员多轮归类咨询与海关预裁定生效/废止版本链；结果：按查询时点裁剪废止裁定并绑定口岸权限的归类答复单
- **运行与存储基线**：零第三方运行时依赖；持久化采用本地 SQLite WAL 事务与原子 JSON 快照写入，支持只读目录挂载下自动回退临时运行目录。

## 2. 子系统职责与模块边界

各功能子系统采用物理子包隔离，仅通过公开契约（`contracts.py` / `service.py` / `__init__.py`）交互，模块依赖保持严格有向无环图（DAG）。

| 子系统 | 核心职责 | 调用入口 | 关键源码 | 对应测试 |
| --- | --- | --- | --- | --- |
| `ruling_section_parser` | 预裁定条文切分与全角税号/中英混排字符级 `[start, end)` 保形 Offset 映射 | 模块门面 `service.py` | `src/tariff_rag_engine/ruling_section_parser/contracts.py` `src/tariff_rag_engine/ruling_section_parser/offset_section_splitter.py` `src/tariff_rag_engine/ruling_section_parser/service.py` | `tests/test_ruling_section_parser.py` |
| `turn_context_merger` | 报关员多轮追问上下文融合、指代消解与商品属性槽位继承/覆盖 | 模块门面 `service.py` | `src/tariff_rag_engine/turn_context_merger/contracts.py` `src/tariff_rag_engine/turn_context_merger/slot_dialogue_fuser.py` `src/tariff_rag_engine/turn_context_merger/service.py` | `tests/test_turn_context_merger.py` |
| `port_scope_acl_gate` | 口岸关区与报关行 ACL 持久化、半开有效期 `[valid_from, valid_until)` 校验与检索前置裁剪 | 模块门面 `service.py` | `src/tariff_rag_engine/port_scope_acl_gate/contracts.py` `src/tariff_rag_engine/port_scope_acl_gate/customs_acl_evaluator.py` `src/tariff_rag_engine/port_scope_acl_gate/service.py` | `tests/test_port_scope_acl_gate.py` |
| `ruling_hybrid_matcher` | 权限与生效态前置裁剪后的 BM25 + 语义向量 RRF 秩融合与指纹缓存失效 | 模块门面 `service.py` | `src/tariff_rag_engine/ruling_hybrid_matcher/contracts.py` `src/tariff_rag_engine/ruling_hybrid_matcher/rrf_tariff_retriever.py` `src/tariff_rag_engine/ruling_hybrid_matcher/service.py` | `tests/test_ruling_hybrid_matcher.py` |
| `abolish_chain_resolver` | 预裁定废止替代链环检测、生效窗重叠拦截、乐观锁版本更新与废止指纹计算 | 模块门面 `service.py` | `src/tariff_rag_engine/abolish_chain_resolver/contracts.py` `src/tariff_rag_engine/abolish_chain_resolver/supersession_dag_engine.py` `src/tariff_rag_engine/abolish_chain_resolver/service.py` | `tests/test_abolish_chain_resolver.py` |
| `grounding_quote_checker` | 逐句税号证据保形核验（零废止裁定引用）与温度校准 OOD 拒答 | 模块门面 `service.py` | `src/tariff_rag_engine/grounding_quote_checker/contracts.py` `src/tariff_rag_engine/grounding_quote_checker/citation_calibrator.py` `src/tariff_rag_engine/grounding_quote_checker/service.py` | `tests/test_grounding_quote_checker.py` |
| `customs_rag_ledger` | 跨模块零泄漏终审门禁、防篡改签名归类答复单 WAL 落盘与原子 JSON 导出 | 模块门面 `service.py` | `src/tariff_rag_engine/customs_rag_ledger/contracts.py` `src/tariff_rag_engine/customs_rag_ledger/reply_audit_recorder.py` `src/tariff_rag_engine/customs_rag_ledger/service.py` | `tests/test_customs_rag_ledger.py` |

## 3. 边界条件与可靠性设计

下表汇总系统在数值计算、时间窗口、并发版本、数据隔离及状态同步等关键边界上的工程保护策略：

| 边界场景 | 异常风险与背景 | 工程实现方案 | 代码位置 | 验证测试 |
| --- | --- | --- | --- | --- |
| 同义图与依赖环路检测 | 废止替代链有向环检测 | 写入替代边前执行 DFS 环路探测，阻断自环与多跳回环并返回环路径 | `src/tariff_rag_engine/abolish_chain_resolver/supersession_dag_engine.py:57` | `tests/test_abolish_chain_resolver.py::TestAbolishChainResolver::test_cycle_detection_rejects_back_edge_and_self_loop` |
| 半开时间与数值区间边界 | 半开授权有效期边界归属 | 按左闭右开 `[valid_from, valid_until)` 判定口岸授权，右边界精确拒访 | `src/tariff_rag_engine/port_scope_acl_gate/customs_acl_evaluator.py:24` | `tests/test_port_scope_acl_gate.py::TestPortScopeAclGate::test_left_boundary_inclusive_right_boundary_exclusive` |
| 版本生效时间窗重叠控制 | 同家族生效窗重叠拦截 | 校验同归类家族半开生效区间互斥，允许首尾紧邻衔接、拦截正交叠写入 | `src/tariff_rag_engine/abolish_chain_resolver/supersession_dag_engine.py:32` | `tests/test_abolish_chain_resolver.py::TestAbolishChainResolver::test_effective_window_overlap_intercepted_while_abutment_allowed` |
| 并发更新乐观锁冲突拦截 | 乐观锁版本并发写冲突 | 在 SQLite WAL 事务内以 `WHERE ruling_id=? AND version=?` 原子校验并拒绝过期版本提交 | `src/tariff_rag_engine/abolish_chain_resolver/supersession_dag_engine.py:245` | `tests/test_abolish_chain_resolver.py::TestAbolishChainResolver::test_optimistic_lock_rejects_stale_version_commit` |
| 置信度校准与分布外拒识 | 温度校准 OOD 拒答与零废止引用 | 融合证据 logit 经温度缩放 Sigmoid 校准，非税则或低置信咨询输出结构化拒答并拦截废止引用 | `src/tariff_rag_engine/grounding_quote_checker/service.py:76` | `tests/test_grounding_quote_checker.py::TestGroundingQuoteChecker::test_ood_unrelated_query_triggers_calibrated_abstention` |
| 多字节混排与偏移映射保真 | 字符级 Offset 保形映射 | 逐字符簇建立 NFKC 规范化与原文 `[start, end)` 双射表，全角税号与连字/组合音标零漂移 | `src/tariff_rag_engine/ruling_section_parser/offset_section_splitter.py:37` | `tests/test_ruling_section_parser.py::TestRulingSectionParser::test_fullwidth_hs_and_unicode_conformal_offset` |
| 多路异构分数融合与位置纠偏 | RRF 单通道常量缩放不变性 | 词法 BM25 与稠密语义向量仅通过各自名次进入 RRF 融合，300x/500x 缩放不改最终排序与分值 | `src/tariff_rag_engine/ruling_hybrid_matcher/rrf_tariff_retriever.py:160` | `tests/test_ruling_hybrid_matcher.py::TestRulingHybridMatcher::test_rrf_ranking_strictly_invariant_under_300x_channel_scale` |
| 版本与参数变更缓存自动失效 | 废止与权限变更缓存指纹失效 | 检索缓存绑定 `(chain_version_digest, acl_epoch_digest)`，废止或权限更新即整批清空旧缓存 | `src/tariff_rag_engine/ruling_hybrid_matcher/service.py:59` | `tests/test_ruling_hybrid_matcher.py::TestRulingHybridMatcher::test_abolish_update_invalidates_retrieval_cache` |
| 同编号登记覆盖与废止后重提改回旧状态 | 同一编号生命周期一致受理 | 已存在编号内容不同即拒收，变更仅走乐观锁修订/显式废止/显式恢复；废止/修订/恢复历史只追加 | `src/tariff_rag_engine/abolish_chain_resolver/supersession_dag_engine.py` | `tests/test_ruling_identifier_lifecycle.py` |
| 误废裁定恢复与废止历史留存 | 恢复不抹除废止记录 | 依 `ABOLISHED` 前置快照还原原始生效窗，`ABOLISHED`/`RESTORED` 事件并存 | `src/tariff_rag_engine/abolish_chain_resolver/supersession_dag_engine.py::SupersessionWalRepository.restore_ruling_atomic` | `tests/test_ruling_identifier_lifecycle.py::TestRulingIdentifierLifecycle::test_restore_reuses_original_window_and_keeps_abolition_history` |
| 替代关系指向不存在裁定 | 悬空引用拒收 | 目标存在性前置校验失败即整笔拒收，不落任何部分状态 | `src/tariff_rag_engine/abolish_chain_resolver/supersession_dag_engine.py::SupersessionWalRepository._assert_target_exists_locked` | `tests/test_ruling_identifier_lifecycle.py::TestRulingIdentifierLifecycle::test_registration_with_dangling_supersession_target_is_rejected` |
| 撤回授权再登记悄悄恢复 | 撤回不静默复权 | `revoked` 编号普通登记重提拒收，仅显式 `restore_grant` 可复权且历史留存 | `src/tariff_rag_engine/port_scope_acl_gate/customs_acl_evaluator.py::CustomsAclRepository.upsert_grant` | `tests/test_acl_grant_lifecycle.py::TestAclGrantLifecycle::test_reregistration_of_revoked_grant_cannot_silently_restore` |
| 两笔改权并发旧版本末位覆盖 | 修订号乐观锁拦截 | 预裁定按 `expected_version`、授权按 `expected_revision` 原子校验，旧版本提交 `409` | `src/tariff_rag_engine/port_scope_acl_gate/customs_acl_evaluator.py::CustomsAclRepository.upsert_grant` | `tests/test_api_acceptance_receipts.py::TestApiAcceptanceReceipts::test_concurrent_acl_revision_stale_submit_is_409` |
| 提交无受理凭证与可达性说明 | 每次提交返回回执 | 回执写明受理结果、最终版本、检索可达性与历史留存标记 | `src/tariff_rag_engine/core/receipts.py` | `tests/test_api_acceptance_receipts.py::TestApiAcceptanceReceipts::test_register_returns_receipt_with_version_and_retrievability` |

## 4. 核心不变式与一致性约束

- **编号生命周期单一受理口径**：登记入口、检索入口与口岸授权入口对同一编号共享一条生命周期。已存在 `ruling_id`/`grant_id` 仅在内容逐字段一致时幂等空操作，内容不同即拒收；一切变更走乐观锁修订、显式废止或显式恢复，绝不静默覆盖既有状态。
- **历史只追加**：`ruling_version_history` 与 `port_acl_grant_history` 追加记录版本、废止/撤回与恢复事件及前置快照，废止记录与旧版本永久保留；误废裁定依历史快照恢复原始生效窗后重新可检索。
- **悬空替代拒收**：任何 `superseded_by` / `link_supersession` / 废止替代目标必须已存在，否则整笔拒收且不落部分状态。
- **撤回不静默复权**：`revoked=1` 授权普通登记重提拒收，仅可显式 `restore_grant`，`revoked` 标志不得在改版中翻转。
- **提交必有回执**：每次登记/废止/恢复/授权改版/撤权提交返回 `SubmissionReceipt`，写明受理结果、最终版本与以受理时点为探针的后续检索可达性。
- **版本与缓存一致性**：每次策略、词典、特征契约或权限配置发生发布或回滚，均生成确定性配置指纹并同步失效关联子系统缓存。
- **并发写原子性**：所有状态切换均在 SQLite WAL 事务内执行版本校验与原子落盘，过期提交直接拒绝并保留错误码。
- **数值与边界稳定性**：概率归一化、方差归约与空集指标计算均经过极端值保护，确保无 `NaN` / `Inf` 或除零异常。

## 5. 运行边界与非目标范围

- 本系统定位为单机离线自足的检索/推荐核心引擎（CLI + 标准库 HTTP 服务），不依赖外部消息队列、分布式向量库或第三方 Python 运行时包。
- 持久化状态默认写入本地 SQLite WAL 数据库与原子 JSON 快照文件；容器部署支持纯标准库跨架构（`arm64` / `amd64`）无网运行。
