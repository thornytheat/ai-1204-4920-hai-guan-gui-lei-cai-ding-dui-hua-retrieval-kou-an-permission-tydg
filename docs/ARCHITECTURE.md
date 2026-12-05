# 架构与核心设计 · tariff_rag_engine

- **运行栈**：Python 3.11 标准库（CLI + HTTP JSON API + SQLite WAL）

## 子系统与模块边界

| 子系统 | 核心职责 | 核心源码 | 单元测试 |
| --- | --- | --- | --- |
| `ruling_section_parser` | 预裁定条文切分与全角税号/中英混排字符级 `[start, end)` 保形 Offset 映射 | `src/tariff_rag_engine/ruling_section_parser/contracts.py` `src/tariff_rag_engine/ruling_section_parser/offset_section_splitter.py` `src/tariff_rag_engine/ruling_section_parser/service.py` | `tests/test_ruling_section_parser.py` |
| `turn_context_merger` | 报关员多轮追问上下文融合、指代消解与商品属性槽位继承/覆盖 | `src/tariff_rag_engine/turn_context_merger/contracts.py` `src/tariff_rag_engine/turn_context_merger/slot_dialogue_fuser.py` `src/tariff_rag_engine/turn_context_merger/service.py` | `tests/test_turn_context_merger.py` |
| `port_scope_acl_gate` | 口岸关区与报关行 ACL 持久化、半开有效期 `[valid_from, valid_until)` 校验与检索前置裁剪 | `src/tariff_rag_engine/port_scope_acl_gate/contracts.py` `src/tariff_rag_engine/port_scope_acl_gate/customs_acl_evaluator.py` `src/tariff_rag_engine/port_scope_acl_gate/service.py` | `tests/test_port_scope_acl_gate.py` |
| `ruling_hybrid_matcher` | 权限与生效态前置裁剪后的 BM25 + 语义向量 RRF 秩融合与指纹缓存失效 | `src/tariff_rag_engine/ruling_hybrid_matcher/contracts.py` `src/tariff_rag_engine/ruling_hybrid_matcher/rrf_tariff_retriever.py` `src/tariff_rag_engine/ruling_hybrid_matcher/service.py` | `tests/test_ruling_hybrid_matcher.py` |
| `abolish_chain_resolver` | 预裁定废止替代链环检测、生效窗重叠拦截、乐观锁版本更新与废止指纹计算 | `src/tariff_rag_engine/abolish_chain_resolver/contracts.py` `src/tariff_rag_engine/abolish_chain_resolver/supersession_dag_engine.py` `src/tariff_rag_engine/abolish_chain_resolver/service.py` | `tests/test_abolish_chain_resolver.py` |
| `grounding_quote_checker` | 逐句税号证据保形核验（零废止裁定引用）与温度校准 OOD 拒答 | `src/tariff_rag_engine/grounding_quote_checker/contracts.py` `src/tariff_rag_engine/grounding_quote_checker/citation_calibrator.py` `src/tariff_rag_engine/grounding_quote_checker/service.py` | `tests/test_grounding_quote_checker.py` |
| `customs_rag_ledger` | 跨模块零泄漏终审门禁、防篡改签名归类答复单 WAL 落盘与原子 JSON 导出 | `src/tariff_rag_engine/customs_rag_ledger/contracts.py` `src/tariff_rag_engine/customs_rag_ledger/reply_audit_recorder.py` `src/tariff_rag_engine/customs_rag_ledger/service.py` | `tests/test_customs_rag_ledger.py` |

## 关键工程约束与不变量

| 约束编号 | 边界场景与工程实现 | 实现位置 | 回归测试 |
| --- | --- | --- | --- |
| INV-01 | 废止替代链有向环检测：写入替代边前执行 DFS 环路探测，阻断自环与多跳回环并返回环路径 | `src/tariff_rag_engine/abolish_chain_resolver/supersession_dag_engine.py:57` | `tests/test_abolish_chain_resolver.py::TestAbolishChainResolver::test_cycle_detection_rejects_back_edge_and_self_loop` |
| INV-02 | 半开授权有效期边界归属：按左闭右开 `[valid_from, valid_until)` 判定口岸授权，右边界精确拒访 | `src/tariff_rag_engine/port_scope_acl_gate/customs_acl_evaluator.py:24` | `tests/test_port_scope_acl_gate.py::TestPortScopeAclGate::test_left_boundary_inclusive_right_boundary_exclusive` |
| INV-03 | 同家族生效窗重叠拦截：校验同归类家族半开生效区间互斥，允许首尾紧邻衔接、拦截正交叠写入 | `src/tariff_rag_engine/abolish_chain_resolver/supersession_dag_engine.py:32` | `tests/test_abolish_chain_resolver.py::TestAbolishChainResolver::test_effective_window_overlap_intercepted_while_abutment_allowed` |
| INV-04 | 乐观锁版本并发写冲突：在 SQLite WAL 事务内以 `WHERE ruling_id=? AND version=?` 原子校验并拒绝过期版本提交 | `src/tariff_rag_engine/abolish_chain_resolver/supersession_dag_engine.py:245` | `tests/test_abolish_chain_resolver.py::TestAbolishChainResolver::test_optimistic_lock_rejects_stale_version_commit` |
| INV-05 | 温度校准 OOD 拒答与零废止引用：融合证据 logit 经温度缩放 Sigmoid 校准，非税则或低置信咨询输出结构化拒答并拦截废止引用 | `src/tariff_rag_engine/grounding_quote_checker/service.py:76` | `tests/test_grounding_quote_checker.py::TestGroundingQuoteChecker::test_ood_unrelated_query_triggers_calibrated_abstention` |
| INV-06 | 字符级 Offset 保形映射：逐字符簇建立 NFKC 规范化与原文 `[start, end)` 双射表，全角税号与连字/组合音标零漂移 | `src/tariff_rag_engine/ruling_section_parser/offset_section_splitter.py:37` | `tests/test_ruling_section_parser.py::TestRulingSectionParser::test_fullwidth_hs_and_unicode_conformal_offset` |
| INV-07 | RRF 单通道常量缩放不变性：词法 BM25 与稠密语义向量仅通过各自名次进入 RRF 融合，300x/500x 缩放不改最终排序与分值 | `src/tariff_rag_engine/ruling_hybrid_matcher/rrf_tariff_retriever.py:160` | `tests/test_ruling_hybrid_matcher.py::TestRulingHybridMatcher::test_rrf_ranking_strictly_invariant_under_300x_channel_scale` |
| INV-08 | 废止与权限变更缓存指纹失效：检索缓存绑定 `(chain_version_digest, acl_epoch_digest)`，废止或权限更新即整批清空旧缓存 | `src/tariff_rag_engine/ruling_hybrid_matcher/service.py:59` | `tests/test_ruling_hybrid_matcher.py::TestRulingHybridMatcher::test_abolish_update_invalidates_retrieval_cache` |
| INV-09 | 同编号登记禁止静默覆盖：已存在 `ruling_id` 内容不同即拒收，不把已废止/已修订记录改回旧状态 | `src/tariff_rag_engine/abolish_chain_resolver/supersession_dag_engine.py::SupersessionWalRepository.insert_ruling` | `tests/test_ruling_identifier_lifecycle.py::TestRulingIdentifierLifecycle::test_rebinding_same_id_after_abolition_is_rejected_not_resurrected` |
| INV-10 | 废止/修订/恢复历史只追加：废止记录与历史版本永久保留，误废可依快照恢复使用 | `src/tariff_rag_engine/abolish_chain_resolver/supersession_dag_engine.py::SupersessionWalRepository.restore_ruling_atomic` | `tests/test_ruling_identifier_lifecycle.py::TestRulingIdentifierLifecycle::test_restore_reuses_original_window_and_keeps_abolition_history` |
| INV-11 | 替代关系悬空拒收：指向不存在的裁定编号整笔拒收，不落部分状态 | `src/tariff_rag_engine/abolish_chain_resolver/supersession_dag_engine.py::SupersessionWalRepository._assert_target_exists_locked` | `tests/test_ruling_identifier_lifecycle.py::TestRulingIdentifierLifecycle::test_registration_with_dangling_supersession_target_is_rejected` |
| INV-12 | 撤回授权不静默复权：`revoked` 编号普通登记重提拒收，仅可显式恢复且历史留存 | `src/tariff_rag_engine/port_scope_acl_gate/customs_acl_evaluator.py::CustomsAclRepository.upsert_grant` | `tests/test_acl_grant_lifecycle.py::TestAclGrantLifecycle::test_reregistration_of_revoked_grant_cannot_silently_restore` |
| INV-13 | 每次提交返回受理回执：写明受理结果、最终版本与后续检索可达性 | `src/tariff_rag_engine/core/receipts.py` | `tests/test_api_acceptance_receipts.py::TestApiAcceptanceReceipts::test_register_returns_receipt_with_version_and_retrievability` |
