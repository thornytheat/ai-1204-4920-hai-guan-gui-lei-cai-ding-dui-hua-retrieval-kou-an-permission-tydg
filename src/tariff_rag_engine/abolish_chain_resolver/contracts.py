"""M5 预裁定生效/废止替代链与乐观锁版本控制契约定义。"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from enum import Enum
from typing import Any


class RulingLifecycleStatus(str, Enum):
    ACTIVE = "ACTIVE"
    ABOLISHED = "ABOLISHED"
    SUSPENDED = "SUSPENDED"


class RulingIdentifierConflictError(ValueError):
    """同一 ruling_id 已存在且本次提交业务内容不同，拒绝原地覆盖。

    这是"登记入口对同一编号覆盖、废止后重提改回旧状态"的根因拦截点：
    已登记编号的任何变更都必须走 ``expected_version`` 乐观锁修订、显式废止或显式恢复，
    绝不接受以"重新登记"名义静默覆盖既有生命周期状态。
    """

    def __init__(self, ruling_id: str, differing_fields: tuple[str, ...] = ()) -> None:
        self.ruling_id = ruling_id
        self.differing_fields = differing_fields
        joined = ", ".join(differing_fields) if differing_fields else "unknown"
        super().__init__(
            f"ruling {ruling_id} already exists with different content ({joined}); "
            "re-submission must use expected_version revision, explicit abolish or explicit restore"
        )


class SupersessionTargetNotFoundError(ValueError):
    """替代/废止关系指向不存在的裁定编号，整笔提交拒收。"""

    def __init__(self, missing_ruling_id: str, source_ruling_id: str | None = None) -> None:
        self.missing_ruling_id = missing_ruling_id
        self.source_ruling_id = source_ruling_id
        source = f" from {source_ruling_id}" if source_ruling_id else ""
        super().__init__(
            f"supersession target {missing_ruling_id} does not exist{source}; submission rejected"
        )


class RulingStateTransitionError(ValueError):
    """对当前生命周期状态执行了不允许的状态迁移。"""

    def __init__(self, ruling_id: str, current_status: RulingLifecycleStatus, attempted: str) -> None:
        self.ruling_id = ruling_id
        self.current_status = current_status
        self.attempted = attempted
        super().__init__(
            f"ruling {ruling_id} is {current_status.value}; cannot {attempted}"
        )


class RulingRestoreWindowUnrecoverableError(ValueError):
    """误废恢复时缺少可还原的原始生效窗（历史快照），无法安全恢复使用。"""

    def __init__(self, ruling_id: str) -> None:
        self.ruling_id = ruling_id
        super().__init__(
            f"ruling {ruling_id} has no retained pre-abolition effective window snapshot; "
            "restore requires a prior recorded abolition via abolish_ruling"
        )


class SupersessionCycleError(ValueError):
    """替代/废止链存在有向环。"""

    def __init__(self, cycle_path: tuple[str, ...]) -> None:
        self.cycle_path = cycle_path
        super().__init__(f"supersession cycle detected: {' -> '.join(cycle_path)}")


class EffectiveWindowOverlapError(ValueError):
    """同归类家族预裁定生效时间窗重叠。"""

    def __init__(self, family_key: str, new_ruling_id: str, conflict_ruling_id: str) -> None:
        self.family_key = family_key
        self.new_ruling_id = new_ruling_id
        self.conflict_ruling_id = conflict_ruling_id
        super().__init__(
            f"effective window overlap in family {family_key}: {new_ruling_id} conflicts with {conflict_ruling_id}"
        )


class StaleRulingVersionError(RuntimeError):
    """乐观锁版本号不匹配，拒绝覆盖更新。"""

    def __init__(self, ruling_id: str, expected_version: int, actual_version: int) -> None:
        self.ruling_id = ruling_id
        self.expected_version = expected_version
        self.actual_version = actual_version
        super().__init__(
            f"optimistic lock conflict on {ruling_id}: expected version {expected_version}, actual {actual_version}"
        )


class RulingNotFoundError(KeyError):
    """目标预裁定记录不存在。"""


@dataclass(frozen=True)
class CustomsRulingRecord:
    """持久化于 SQLite WAL 的海关预裁定记录与版本元数据。"""

    ruling_id: str
    ruling_family_key: str
    hs_code: str
    title: str
    port_scope: str
    allowed_broker_firms: tuple[str, ...]
    effective_from: str
    effective_until: str | None
    status: RulingLifecycleStatus
    abolished_at: str | None = None
    superseded_by: str | None = None
    version: int = 1
    raw_text: str = ""

    def to_dict(self) -> dict[str, Any]:
        payload = asdict(self)
        payload["allowed_broker_firms"] = list(self.allowed_broker_firms)
        payload["status"] = self.status.value
        return payload


@dataclass(frozen=True)
class ChainResolutionSnapshot:
    """按指定查询时点裁剪废止/过期裁定后的生效集合与缓存失效指纹。"""

    query_ts: str
    chain_version_digest: str
    active_rulings: tuple[CustomsRulingRecord, ...]
    abolished_or_expired_ids: tuple[str, ...]
    successor_map: dict[str, str] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "query_ts": self.query_ts,
            "chain_version_digest": self.chain_version_digest,
            "active_ruling_ids": [r.ruling_id for r in self.active_rulings],
            "abolished_or_expired_ids": list(self.abolished_or_expired_ids),
            "successor_map": dict(self.successor_map),
        }


@dataclass(frozen=True)
class RulingSubmissionResult:
    """预裁定登记/废止/恢复提交结果与对应受理回执。"""

    record: CustomsRulingRecord | None
    created_successor: CustomsRulingRecord | None
    receipt: SubmissionReceipt

    def to_dict(self) -> dict[str, Any]:
        return {
            "record": self.record.to_dict() if self.record else None,
            "created_successor": self.created_successor.to_dict() if self.created_successor else None,
            "receipt": self.receipt.to_dict(),
        }


@dataclass(frozen=True)
class RulingHistoryEntry:
    """预裁定版本/生命周期事件历史条目（只追加、不可覆盖）。"""

    history_id: int
    ruling_id: str
    version: int
    event_type: str
    effective_at: str | None
    successor_ruling_id: str | None
    recorded_at: str
    snapshot: dict[str, Any]

    def to_dict(self) -> dict[str, Any]:
        return {
            "history_id": self.history_id,
            "ruling_id": self.ruling_id,
            "version": self.version,
            "event_type": self.event_type,
            "effective_at": self.effective_at,
            "successor_ruling_id": self.successor_ruling_id,
            "recorded_at": self.recorded_at,
            "snapshot": dict(self.snapshot),
        }

