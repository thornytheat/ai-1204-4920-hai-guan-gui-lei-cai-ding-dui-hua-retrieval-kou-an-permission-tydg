> 本地环境准备见 [RUNNING.md](RUNNING.md)。当前执行环境不提供 Docker，不要先尝试 `docker compose`。

# tariff_rag_engine

海关归类裁定对话检索与口岸权限废止版本失效引擎（Python 3.11 纯标准库实现）。

## 业务定位

面向报关行多轮税则归类咨询场景，将报关员多轮商品追问与海关预裁定生效/废止替代链、口岸关区授权表联动：在检索打分之前先按查询时点裁剪已废止或未生效裁定，再按口岸关区与报关行半开授权有效期 `[valid_from, valid_until)` 前置裁剪越权裁定，随后在合法子集上执行税则 BM25 + 语义向量 RRF 秩融合检索，并对输出答复逐句执行原文字符级 `[start, end)` 保形引用核验与温度校准 OOD 拒答，最终在 SQLite WAL 持久层落盘防篡改签名的归类答复单并支持原子 JSON 导出。

## 架构与七大独立模块

| 模块编号 | 子包路径 | 职责摘要 |
| --- | --- | --- |
| M1 | `src/tariff_rag_engine/ruling_section_parser` | 预裁定公告条文切分、全角税号与中英混排字符级 `[start, end)` 保形 Offset 映射 |
| M2 | `src/tariff_rag_engine/turn_context_merger` | 报关员多轮归类追问指代消解、商品属性槽位继承与显式覆盖追踪 |
| M3 | `src/tariff_rag_engine/port_scope_acl_gate` | 口岸关区与报关行 SQLite WAL 授权管理、半开有效期 `[start, end)` 边界校验与检索前置裁剪 |
| M4 | `src/tariff_rag_engine/ruling_hybrid_matcher` | 权限与生效态前置裁剪后的 BM25 + 语义向量 RRF 秩融合与版本指纹缓存失效 |
| M5 | `src/tariff_rag_engine/abolish_chain_resolver` | 预裁定生效/废止替代 DAG 环检测、生效窗重叠拦截、乐观锁修订与链指纹计算 |
| M6 | `src/tariff_rag_engine/grounding_quote_checker` | 逐句税号证据保形核验（零废止裁定引用）与温度缩放置信度校准 OOD 拒答 |
| M7 | `src/tariff_rag_engine/customs_rag_ledger` | 全链路编排、零废止/零越权泄漏终审门禁、防篡改签名答复单落盘与原子 JSON 导出 |

## 快速启动与验证

### 1. 运行单元测试（无需第三方包）

```bash
PYTHONPATH=src python3 -m unittest discover -s tests -p "test_*.py" -v
```

### 2. 运行 CLI 演示与退化陷阱自检

```bash
# 正常多轮咨询、缓存命中、废止替代链演进与缓存失效
PYTHONPATH=src python3 -m tariff_rag_engine.cli demo

# 8 类边界退化与陷阱拦截诊断
PYTHONPATH=src python3 -m tariff_rag_engine.cli degraded
```

其他子命令：

```bash
# 单次自定义多轮咨询
PYTHONPATH=src python3 -m tariff_rag_engine.cli consult \
  --db ./data/tariff_rag.sqlite3 \
  --broker-firm-id BRK-SH-HAIGANG \
  --customs-district SH-2200 \
  --turn "工业变频器用IGBT功率模块，1200V，铜基板" \
  --turn "门极驱动改为直流24V，按保税港区进口申报"

# 乐观锁废止指定预裁定
PYTHONPATH=src python3 -m tariff_rag_engine.cli abolish \
  --db ./data/tariff_rag.sqlite3 \
  --ruling-id SH2200-2025-0318 \
  --expected-version 1 \
  --abolished-at 2026-06-01T00:00:00Z

# 查询并原子导出台账 JSON
PYTHONPATH=src python3 -m tariff_rag_engine.cli ledger \
  --db ./data/tariff_rag.sqlite3 \
  --export-path ./exports/tariff_ledger.json
```

### 3. 启动 HTTP API 服务

```bash
PYTHONPATH=src python3 -m tariff_rag_engine.api --host 0.0.0.0 --port 8000
```

或通过 Docker Compose 一键部署（宿主机默认映射端口 `18220 -> 8000`，兼容 Apple Silicon arm64 与 x86_64）：

```bash
docker compose up --build -d
curl http://127.0.0.1:18220/healthz
curl http://127.0.0.1:18220/routes
```

## 文档索引

- 契约与状态传播规范：[docs/SPEC.md](docs/SPEC.md)
- `docs/ARCHITECTURE.md`：子系统边界、关键工程约束与回归测试索引。
- 策略配置：[configs/tariff_rag_policy.json](configs/tariff_rag_policy.json)
