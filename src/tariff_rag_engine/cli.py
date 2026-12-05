"""海关归类裁定对话检索引擎命令行入口（支持 demo / degraded / abolish / consult / ledger）。"""

from __future__ import annotations

import argparse
import json
import sys
import tempfile
from pathlib import Path
from typing import Any, Sequence

from tariff_rag_engine.abolish_chain_resolver.contracts import (
    EffectiveWindowOverlapError,
    RulingIdentifierConflictError,
    RulingNotFoundError,
    RulingRestoreWindowUnrecoverableError,
    RulingStateTransitionError,
    StaleRulingVersionError,
    SupersessionCycleError,
    SupersessionTargetNotFoundError,
)
from tariff_rag_engine.customs_rag_ledger.service import CustomsRagLedgerService
from tariff_rag_engine.port_scope_acl_gate.contracts import (
    RevokedGrantReRegistrationError,
    StaleAclRevisionError,
)


def default_sample_dir() -> Path:
    return Path(__file__).resolve().parents[2] / "sample_data"


def _emit_json(payload: dict[str, Any]) -> None:
    print(json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True))


def _ensure_seeded(service: CustomsRagLedgerService, sample_dir: Path) -> None:
    if not service.chain.list_all_rulings():
        service.seed_from_sample_dir(sample_dir)


def run_demo_command(db_path: Path | None, sample_dir: Path) -> dict[str, Any]:
    """执行端到端多轮归类咨询、废止替代链更新与缓存失效演示。"""
    if db_path is None:
        with tempfile.TemporaryDirectory(prefix="tariff_rag_demo_") as tmp:
            return _execute_demo_with_db(Path(tmp) / "demo.sqlite3", sample_dir, Path(tmp) / "ledger.json")
    export_target = db_path.parent / "demo_ledger_export.json"
    return _execute_demo_with_db(db_path, sample_dir, export_target)


def _execute_demo_with_db(db_path: Path, sample_dir: Path, export_path: Path) -> dict[str, Any]:
    service = CustomsRagLedgerService(db_path=db_path)
    seed_info = service.seed_from_sample_dir(sample_dir)
    consult_doc = json.loads((sample_dir / "broker_consultations.json").read_text(encoding="utf-8"))
    events_doc = json.loads((sample_dir / "abolish_update_events.json").read_text(encoding="utf-8"))

    slips = [service.consult_and_record(item) for item in consult_doc["consultations"]]
    # 重复执行一次相同咨询以验证检索缓存命中
    repeat_slip = service.consult_and_record(consult_doc["consultations"][1])

    # 执行一次废止替代事件，触发 chain_version_digest 变化与检索缓存失效
    evt = events_doc["events"][0]
    abolished, successor, new_digest = service.chain.abolish_ruling(
        ruling_id=evt["target_ruling_id"],
        expected_version=int(evt["expected_version"]),
        abolished_at=evt["abolished_at"],
        successor_ruling=evt["successor_ruling"],
    )

    # 在新版本生效时点重查伺服驱动器，验证旧裁定被剔除且命中 2026 修订版
    post_abolish_req = dict(consult_doc["consultations"][1])
    post_abolish_req["session_id"] = "CONS-SH-2026-002-POST-ABOLISH"
    post_abolish_req["query_ts"] = "2026-06-15T10:00:00Z"
    post_slip = service.consult_and_record(post_abolish_req)
    export_summary = service.export_ledger_json(export_path)

    return {
        "mode": "demo",
        "seed": seed_info,
        "consultations": [s.to_dict() for s in slips],
        "cache_hit_verification": {
            "reply_id": repeat_slip.reply_id,
            "cache_hit": repeat_slip.cache_hit,
            "resolved_hs_code": repeat_slip.resolved_hs_code,
        },
        "abolish_transition": {
            "abolished_ruling_id": abolished.ruling_id,
            "abolished_version": abolished.version,
            "successor_ruling_id": successor.ruling_id if successor else None,
            "new_chain_version_digest": new_digest,
            "post_abolish_hs_code": post_slip.resolved_hs_code,
            "post_abolish_primary_ruling": post_slip.primary_ruling_id,
            "post_abolish_cache_hit": post_slip.cache_hit,
            "cache_invalidations": service.matcher.cache_invalidation_count,
        },
        "ledger_export": export_summary.to_dict(),
    }


def run_degraded_command(db_path: Path | None, sample_dir: Path) -> dict[str, Any]:
    """执行 8 类边界与退化陷阱诊断套件。"""
    if db_path is None:
        with tempfile.TemporaryDirectory(prefix="tariff_rag_degraded_") as tmp:
            service = CustomsRagLedgerService(db_path=Path(tmp) / "degraded.sqlite3")
            seed_info = service.seed_from_sample_dir(sample_dir)
            diagnostics = service.run_degraded_diagnostics(sample_dir)
            return {"mode": "degraded", "seed": seed_info, "diagnostics": diagnostics}
    service = CustomsRagLedgerService(db_path=db_path)
    _ensure_seeded(service, sample_dir)
    diagnostics = service.run_degraded_diagnostics(sample_dir)
    return {"mode": "degraded", "diagnostics": diagnostics}


def run_abolish_command(args: argparse.Namespace, sample_dir: Path) -> dict[str, Any]:
    """执行单条预裁定废止（乐观锁版本控制）。"""
    db_path = Path(args.db)
    service = CustomsRagLedgerService(db_path=db_path)
    _ensure_seeded(service, sample_dir)
    successor_payload = json.loads(args.successor_json) if args.successor_json else None
    try:
        result = service.chain.abolish_ruling_with_receipt(
            ruling_id=args.ruling_id,
            expected_version=args.expected_version,
            abolished_at=args.abolished_at,
            successor_ruling=successor_payload,
        )
        return {
            "mode": "abolish",
            "ok": True,
            "abolished_ruling": result.record.to_dict() if result.record else None,
            "successor_ruling": result.created_successor.to_dict() if result.created_successor else None,
            "receipt": result.receipt.to_dict(),
            "chain_version_digest": result.receipt.chain_version_digest,
        }
    except (
        SupersessionCycleError,
        EffectiveWindowOverlapError,
        StaleRulingVersionError,
        RulingStateTransitionError,
        RulingIdentifierConflictError,
        SupersessionTargetNotFoundError,
        RulingNotFoundError,
        ValueError,
    ) as exc:
        return {"mode": "abolish", "ok": False, "error": type(exc).__name__, "detail": str(exc)}


def run_restore_command(args: argparse.Namespace, sample_dir: Path) -> dict[str, Any]:
    """恢复误废预裁定（保留废止记录与历史版本）。"""
    db_path = Path(args.db)
    service = CustomsRagLedgerService(db_path=db_path)
    _ensure_seeded(service, sample_dir)
    try:
        result = service.chain.restore_ruling_with_receipt(
            args.ruling_id,
            expected_version=args.expected_version,
            probe_query_ts=args.probe_query_ts,
        )
        return {
            "mode": "restore",
            "ok": True,
            "restored_ruling": result.record.to_dict() if result.record else None,
            "receipt": result.receipt.to_dict(),
            "history": service.chain.list_ruling_history(args.ruling_id),
        }
    except (
        RulingRestoreWindowUnrecoverableError,
        RulingStateTransitionError,
        StaleRulingVersionError,
        RulingNotFoundError,
        ValueError,
    ) as exc:
        return {"mode": "restore", "ok": False, "error": type(exc).__name__, "detail": str(exc)}


def run_register_command(args: argparse.Namespace, sample_dir: Path) -> dict[str, Any]:
    """登记单份预裁定并输出受理回执。"""
    db_path = Path(args.db)
    service = CustomsRagLedgerService(db_path=db_path)
    _ensure_seeded(service, sample_dir)
    ruling_payload = json.loads(args.ruling_json)
    try:
        result = service.chain.register_ruling_with_receipt(
            ruling_payload, probe_query_ts=args.probe_query_ts
        )
        return {
            "mode": "register",
            "ok": True,
            "ruling": result.record.to_dict() if result.record else None,
            "receipt": result.receipt.to_dict(),
            "history": service.chain.list_ruling_history(result.receipt.target_id),
        }
    except (
        RulingIdentifierConflictError,
        SupersessionCycleError,
        EffectiveWindowOverlapError,
        SupersessionTargetNotFoundError,
        ValueError,
        KeyError,
    ) as exc:
        return {"mode": "register", "ok": False, "error": type(exc).__name__, "detail": str(exc)}


def run_acl_command(args: argparse.Namespace, sample_dir: Path) -> dict[str, Any]:
    """授权登记/撤回/复权并输出受理回执。"""
    db_path = Path(args.db)
    service = CustomsRagLedgerService(db_path=db_path)
    _ensure_seeded(service, sample_dir)
    try:
        if args.acl_action == "register":
            if not args.grant_json:
                raise ValueError("--grant-json required for register")
            result = service.acl.register_grant_with_receipt(
                json.loads(args.grant_json),
                expected_revision=args.expected_revision,
                probe_query_ts=args.probe_query_ts,
            )
            return {"mode": "acl", "ok": True, "grant": result.grant.to_dict(), "receipt": result.receipt.to_dict()}
        if args.acl_action == "revoke":
            result = service.acl.revoke_grant_with_receipt(
                args.grant_id,
                expected_revision=args.expected_revision,
                probe_query_ts=args.probe_query_ts,
            )
            if result is None:
                return {"mode": "acl", "ok": False, "error": "GrantNotFoundOrAlreadyRevoked"}
            return {
                "mode": "acl",
                "ok": True,
                "grant": result.grant.to_dict(),
                "receipt": result.receipt.to_dict(),
                "history": service.acl.list_grant_history(args.grant_id),
            }
        if args.acl_action == "restore":
            result = service.acl.restore_grant_with_receipt(
                args.grant_id,
                expected_revision=args.expected_revision,
                probe_query_ts=args.probe_query_ts,
            )
            return {"mode": "acl", "ok": True, "grant": result.grant.to_dict(), "receipt": result.receipt.to_dict()}
        raise ValueError(f"unknown acl action: {args.acl_action}")
    except (RevokedGrantReRegistrationError, StaleAclRevisionError, ValueError, KeyError) as exc:
        return {"mode": "acl", "ok": False, "error": type(exc).__name__, "detail": str(exc)}


def run_consult_command(args: argparse.Namespace, sample_dir: Path) -> dict[str, Any]:
    """执行自定义报关员多轮咨询并落盘归类答复单。"""
    db_path = Path(args.db)
    service = CustomsRagLedgerService(db_path=db_path)
    _ensure_seeded(service, sample_dir)
    turns = [
        {"turn_index": idx, "speaker": "broker", "text": text}
        for idx, text in enumerate(args.turn, start=1)
    ]
    slip = service.consult_and_record(
        {
            "session_id": args.session_id,
            "broker_firm_id": args.broker_firm_id,
            "customs_district": args.customs_district,
            "query_ts": args.query_ts,
            "turns": turns,
            "lexical_scale": args.lexical_scale,
            "semantic_scale": args.semantic_scale,
        }
    )
    return {"mode": "consult", "reply_slip": slip.to_dict()}


def run_ledger_command(args: argparse.Namespace, sample_dir: Path) -> dict[str, Any]:
    """查看 SQLite WAL 归类答复台账并可选原子导出 JSON。"""
    db_path = Path(args.db)
    service = CustomsRagLedgerService(db_path=db_path)
    _ensure_seeded(service, sample_dir)
    slips = service.list_reply_slips(limit=args.limit)
    result: dict[str, Any] = {
        "mode": "ledger",
        "record_count": len(slips),
        "records": [s.to_dict() for s in slips],
    }
    if args.export_path:
        summary = service.export_ledger_json(args.export_path, limit=args.limit)
        result["export"] = summary.to_dict()
    return result


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="tariff_rag_engine",
        description="海关归类裁定对话检索与口岸权限废止版本失效 CLI",
    )
    parser.add_argument("--sample-dir", type=Path, default=default_sample_dir(), help="样例数据目录")
    sub = parser.add_subparsers(dest="command", required=True)

    p_demo = sub.add_parser("demo", help="运行正常多轮归类咨询与废止链演进演示")
    p_demo.add_argument("--db", type=Path, default=None, help="可选 SQLite WAL 路径")

    p_deg = sub.add_parser("degraded", help="运行 8 类边界与退化陷阱诊断")
    p_deg.add_argument("--db", type=Path, default=None, help="可选 SQLite WAL 路径")

    p_ab = sub.add_parser("abolish", help="按乐观锁版本号废止指定预裁定")
    p_ab.add_argument("--db", type=Path, required=True, help="SQLite WAL 路径")
    p_ab.add_argument("--ruling-id", required=True, help="待废止预裁定编号")
    p_ab.add_argument("--expected-version", type=int, required=True, help="乐观锁期望版本号")
    p_ab.add_argument("--abolished-at", required=True, help="废止生效时间 ISO-8601")
    p_ab.add_argument("--successor-json", default=None, help="可选替代预裁定 JSON 字符串")
    p_ab.add_argument("--probe-query-ts", default=None, help="回执检索可达性探针时点")

    p_res = sub.add_parser("restore", help="恢复误废预裁定并保留废止历史")
    p_res.add_argument("--db", type=Path, required=True, help="SQLite WAL 路径")
    p_res.add_argument("--ruling-id", required=True, help="待恢复预裁定编号")
    p_res.add_argument("--expected-version", type=int, required=True, help="乐观锁期望版本号")
    p_res.add_argument("--probe-query-ts", default=None, help="回执检索可达性探针时点")

    p_reg = sub.add_parser("register", help="登记预裁定并输出受理回执")
    p_reg.add_argument("--db", type=Path, required=True, help="SQLite WAL 路径")
    p_reg.add_argument("--ruling-json", required=True, help="预裁定 JSON 字符串")
    p_reg.add_argument("--probe-query-ts", default=None, help="回执检索可达性探针时点")

    p_acl = sub.add_parser("acl", help="授权登记/撤回/复权并输出受理回执")
    p_acl.add_argument("--db", type=Path, required=True, help="SQLite WAL 路径")
    p_acl.add_argument("--acl-action", choices=("register", "revoke", "restore"), required=True)
    p_acl.add_argument("--grant-json", default=None, help="register 时的授权 JSON 字符串")
    p_acl.add_argument("--grant-id", default=None, help="revoke/restore 时的授权编号")
    p_acl.add_argument("--expected-revision", type=int, default=None, help="乐观修订号")
    p_acl.add_argument("--probe-query-ts", default=None, help="回执检索可达性探针时点")

    p_con = sub.add_parser("consult", help="执行报关员单轮或多轮归类咨询")
    p_con.add_argument("--db", type=Path, required=True, help="SQLite WAL 路径")
    p_con.add_argument("--session-id", default="CLI-SESSION-001")
    p_con.add_argument("--broker-firm-id", required=True)
    p_con.add_argument("--customs-district", required=True)
    p_con.add_argument("--query-ts", default="2026-05-15T10:00:00Z")
    p_con.add_argument("--turn", action="append", required=True, help="报关员提问文本，可多次传入")
    p_con.add_argument("--lexical-scale", type=float, default=1.0)
    p_con.add_argument("--semantic-scale", type=float, default=1.0)

    p_led = sub.add_parser("ledger", help="查询或原子导出归类答复台账")
    p_led.add_argument("--db", type=Path, required=True, help="SQLite WAL 路径")
    p_led.add_argument("--limit", type=int, default=50)
    p_led.add_argument("--export-path", type=Path, default=None)
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    sample_dir: Path = args.sample_dir

    if args.command == "demo":
        _emit_json(run_demo_command(args.db, sample_dir))
        return 0
    if args.command == "degraded":
        _emit_json(run_degraded_command(args.db, sample_dir))
        return 0
    if args.command == "abolish":
        res = run_abolish_command(args, sample_dir)
        _emit_json(res)
        return 0 if res.get("ok") else 1
    if args.command == "restore":
        res = run_restore_command(args, sample_dir)
        _emit_json(res)
        return 0 if res.get("ok") else 1
    if args.command == "register":
        res = run_register_command(args, sample_dir)
        _emit_json(res)
        return 0 if res.get("ok") else 1
    if args.command == "acl":
        res = run_acl_command(args, sample_dir)
        _emit_json(res)
        return 0 if res.get("ok") else 1
    if args.command == "consult":
        _emit_json(run_consult_command(args, sample_dir))
        return 0
    if args.command == "ledger":
        _emit_json(run_ledger_command(args, sample_dir))
        return 0
    return 1


if __name__ == "__main__":
    sys.exit(main())
