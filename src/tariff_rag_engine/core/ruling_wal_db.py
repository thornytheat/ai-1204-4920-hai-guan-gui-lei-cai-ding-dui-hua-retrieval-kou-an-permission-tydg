"""SQLite WAL 事务存储、政策配置加载与原子 JSON 落盘工具。"""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import tempfile
import threading
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator

SCHEMA_DDL = """
CREATE TABLE IF NOT EXISTS port_acl_grants (
    grant_id TEXT PRIMARY KEY,
    broker_firm_id TEXT NOT NULL,
    customs_district TEXT NOT NULL,
    allowed_scopes_json TEXT NOT NULL,
    valid_from TEXT NOT NULL,
    valid_until TEXT NOT NULL,
    role TEXT NOT NULL DEFAULT 'DECLARANT',
    revoked INTEGER NOT NULL DEFAULT 0,
    revision INTEGER NOT NULL DEFAULT 1,
    updated_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_acl_broker_district
    ON port_acl_grants (broker_firm_id, customs_district);

CREATE TABLE IF NOT EXISTS customs_rulings (
    ruling_id TEXT PRIMARY KEY,
    ruling_family_key TEXT NOT NULL,
    hs_code TEXT NOT NULL,
    title TEXT NOT NULL,
    port_scope TEXT NOT NULL,
    allowed_broker_firms_json TEXT NOT NULL,
    effective_from TEXT NOT NULL,
    effective_until TEXT,
    status TEXT NOT NULL,
    abolished_at TEXT,
    superseded_by TEXT,
    version INTEGER NOT NULL DEFAULT 1,
    raw_text TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_rulings_family
    ON customs_rulings (ruling_family_key, status);

CREATE TABLE IF NOT EXISTS ruling_supersession_edges (
    from_ruling_id TEXT NOT NULL,
    to_ruling_id TEXT NOT NULL,
    recorded_at TEXT NOT NULL,
    PRIMARY KEY (from_ruling_id, to_ruling_id)
);

-- 预裁定全量版本与生命周期事件流水：废止/恢复/修订一律追加，绝不原地覆盖。
CREATE TABLE IF NOT EXISTS ruling_version_history (
    history_id INTEGER PRIMARY KEY AUTOINCREMENT,
    ruling_id TEXT NOT NULL,
    version INTEGER NOT NULL,
    event_type TEXT NOT NULL,
    effective_at TEXT,
    successor_ruling_id TEXT,
    prior_snapshot_json TEXT,
    snapshot_json TEXT NOT NULL,
    recorded_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_ruling_history
    ON ruling_version_history (ruling_id, history_id);

-- 口岸授权全量版本流水：新登记、改版、撤回、复权均追加历史，旧版本永不删除。
CREATE TABLE IF NOT EXISTS port_acl_grant_history (
    history_id INTEGER PRIMARY KEY AUTOINCREMENT,
    grant_id TEXT NOT NULL,
    revision INTEGER NOT NULL,
    event_type TEXT NOT NULL,
    prior_snapshot_json TEXT,
    snapshot_json TEXT NOT NULL,
    recorded_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_acl_history
    ON port_acl_grant_history (grant_id, history_id);

CREATE TABLE IF NOT EXISTS tariff_reply_ledger (
    reply_id TEXT PRIMARY KEY,
    session_id TEXT NOT NULL,
    broker_firm_id TEXT NOT NULL,
    customs_district TEXT NOT NULL,
    query_ts TEXT NOT NULL,
    decision_status TEXT NOT NULL,
    resolved_hs_code TEXT,
    calibrated_confidence REAL NOT NULL,
    acl_epoch_digest TEXT NOT NULL,
    chain_version_digest TEXT NOT NULL,
    reply_signature TEXT NOT NULL,
    payload_json TEXT NOT NULL,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS reply_citation_audit (
    audit_id INTEGER PRIMARY KEY AUTOINCREMENT,
    reply_id TEXT NOT NULL,
    ruling_id TEXT NOT NULL,
    hs_code TEXT NOT NULL,
    span_start INTEGER NOT NULL,
    span_end INTEGER NOT NULL,
    quote_excerpt TEXT NOT NULL,
    ruling_status_at_query TEXT NOT NULL,
    port_scope TEXT NOT NULL
);
"""


def parse_iso_utc(value: str) -> datetime:
    """将 ISO-8601 时间字符串解析为带 UTC 时区的 datetime。"""
    cleaned = value.strip()
    if cleaned.endswith("Z"):
        cleaned = cleaned[:-1] + "+00:00"
    parsed = datetime.fromisoformat(cleaned)
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def utc_now_iso() -> str:
    """返回当前 UTC 时间的 ISO-8601 字符串。"""
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def compute_canonical_digest(payload: Any) -> str:
    """对任意 JSON 可序列化对象计算规范化 SHA-256 指纹。"""
    encoded = json.dumps(payload, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def atomic_write_json(target_path: Path | str, payload: Any) -> Path:
    """通过同目录临时文件 + fsync + os.replace 实现原子 JSON 导出。"""
    dest = Path(target_path)
    dest.parent.mkdir(parents=True, exist_ok=True)
    serialized = json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True) + "\n"
    fd, tmp_name = tempfile.mkstemp(prefix=f".{dest.name}.", suffix=".tmp", dir=str(dest.parent))
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(serialized)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, dest)
    except Exception:
        if tmp_path.exists():
            tmp_path.unlink(missing_ok=True)
        raise
    return dest


def load_engine_policy(policy_path: Path | str | None = None) -> dict[str, Any]:
    """加载引擎策略 JSON，缺省回退至仓库 configs/tariff_rag_policy.json。"""
    candidates: list[Path] = []
    if policy_path is not None:
        candidates.append(Path(policy_path))
    env_path = os.environ.get("TARIFF_RAG_POLICY")
    if env_path:
        candidates.append(Path(env_path))
    repo_root = Path(__file__).resolve().parents[3]
    candidates.append(repo_root / "configs" / "tariff_rag_policy.json")
    for candidate in candidates:
        if candidate.is_file():
            return json.loads(candidate.read_text(encoding="utf-8"))
    return {
        "parser": {"max_section_chars": 480, "preserve_fullwidth_offset_map": True},
        "dialogue": {"max_history_turns": 12},
        "acl": {"allow_global_scope": True, "default_deny": True},
        "retrieval": {
            "rrf_k": 60,
            "lexical_weight": 0.55,
            "semantic_weight": 0.45,
            "bm25_k1": 1.4,
            "bm25_b": 0.72,
            "vector_dim": 64,
            "top_k": 5,
            "cache_max_entries": 256,
        },
        "grounding": {
            "temperature": 1.35,
            "ood_abstention_threshold": 0.48,
            "min_evidence_overlap": 0.22,
            "require_zero_abolished_citations": True,
        },
        "ledger": {"signature_algo": "sha256", "atomic_export": True},
    }


class RulingWalDatabase:
    """线程安全的 SQLite WAL 连接与事务管理器。"""

    def __init__(self, db_path: Path | str) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._initialize_schema()

    def _open_connection(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.db_path), timeout=10.0, isolation_level=None)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA synchronous=NORMAL;")
        conn.execute("PRAGMA foreign_keys=ON;")
        conn.execute("PRAGMA busy_timeout=5000;")
        return conn

    def _initialize_schema(self) -> None:
        with self._lock:
            conn = self._open_connection()
            try:
                conn.executescript(SCHEMA_DDL)
            finally:
                conn.close()

    @contextmanager
    def transaction(self) -> Iterator[sqlite3.Connection]:
        with self._lock:
            conn = self._open_connection()
            try:
                conn.execute("BEGIN IMMEDIATE;")
                yield conn
                if conn.in_transaction:
                    conn.execute("COMMIT;")
            except Exception:
                if conn.in_transaction:
                    conn.execute("ROLLBACK;")
                raise
            finally:
                conn.close()

    @contextmanager
    def read_only(self) -> Iterator[sqlite3.Connection]:
        with self._lock:
            conn = self._open_connection()
            try:
                yield conn
            finally:
                conn.close()

    def journal_mode(self) -> str:
        with self.read_only() as conn:
            row = conn.execute("PRAGMA journal_mode;").fetchone()
            return str(row[0]).lower() if row else "unknown"
