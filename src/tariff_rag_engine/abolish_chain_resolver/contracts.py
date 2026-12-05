"""M5 预裁定生效/废止替代链与乐观锁版本控制契约定义。"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from enum import Enum
from typing import Any


class RulingLifecycleStatus(str, Enum):
    ACTIVE = "ACTIVE"
    ABOLISHED = "ABOLISHED"
    SUSPENDED = "SUSPENDED"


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
