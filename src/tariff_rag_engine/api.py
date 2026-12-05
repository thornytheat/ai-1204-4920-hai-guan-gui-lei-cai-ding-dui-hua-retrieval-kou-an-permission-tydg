"""海关归类裁定对话检索引擎纯标准库 ThreadingHTTPServer HTTP API 与无网络 dispatch 路由器。"""

from __future__ import annotations

import argparse
import json
import os
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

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
from tariff_rag_engine.core.ruling_wal_db import utc_now_iso
from tariff_rag_engine.port_scope_acl_gate.contracts import (
    GrantNotFoundError,
    InvalidGrantWindowError,
    RevokedGrantReRegistrationError,
    StaleAclRevisionError,
)

ROUTE_TABLE: tuple[dict[str, str], ...] = (
    {"method": "GET", "path": "/healthz", "summary": "服务健康探针与 SQLite WAL 状态"},
    {"method": "GET", "path": "/routes", "summary": "列出全部 HTTP JSON 路由契约"},
    {"method": "GET", "path": "/api/rulings", "summary": "列出已登记预裁定与废止链指纹"},
    {"method": "POST", "path": "/api/rulings", "summary": "注册新预裁定（同编号覆盖拒收，返回受理回执）"},
    {"method": "GET", "path": "/api/rulings/history", "summary": "查询预裁定版本与废止/恢复事件历史"},
    {"method": "POST", "path": "/api/rulings/abolish", "summary": "按乐观锁版本废止旧裁定并写入替代裁定"},
    {"method": "POST", "path": "/api/rulings/restore", "summary": "恢复误废裁定（保留废止记录与历史版本）"},
    {"method": "GET", "path": "/api/acl/grants", "summary": "列出全部口岸关区与报关行 ACL 授权"},
    {"method": "POST", "path": "/api/acl/grants", "summary": "注册或更新半开有效期口岸授权（撤回编号需显式复权）"},
    {"method": "POST", "path": "/api/acl/revoke", "summary": "按修订号撤回口岸授权"},
    {"method": "POST", "path": "/api/acl/restore", "summary": "显式恢复已撤回授权（保留撤回历史）"},
    {"method": "GET", "path": "/api/acl/history", "summary": "查询口岸授权修订与撤回/复权历史"},
    {"method": "POST", "path": "/api/consult", "summary": "报关员多轮归类咨询并落盘签名答复单"},
    {"method": "GET", "path": "/api/ledger", "summary": "查询已落盘归类答复台账记录"},
    {"method": "POST", "path": "/api/ledger/export", "summary": "原子导出归类答复台账 JSON"},
    {"method": "POST", "path": "/api/diagnostics/degraded", "summary": "执行 8 类边界退化与陷阱拦截自检"},
)


def _default_sample_dir() -> Path:
    return Path(__file__).resolve().parents[2] / "sample_data"


class TariffApiRouter:
    """无网络纯函数分发器，供 ThreadingHTTPServer 与单元测试直接调用。"""

    def __init__(
        self,
        service: CustomsRagLedgerService,
        sample_dir: Path | None = None,
        export_dir: Path | None = None,
    ) -> None:
        self.service = service
        self.sample_dir = sample_dir or _default_sample_dir()
        self.export_dir = export_dir or Path(os.environ.get("TARIFF_RAG_EXPORT_DIR", "./exports"))

    def dispatch(
        self,
        method: str,
        raw_path: str,
        payload: dict[str, Any] | None = None,
    ) -> tuple[int, dict[str, Any]]:
        """路由分发并返回 (HTTP状态码, JSON字典)。"""
        verb = method.upper()
        parsed = urlparse(raw_path)
        path = parsed.path.rstrip("/") or "/"
        query_params = parse_qs(parsed.query)
        body = payload or {}

        if verb == "GET" and path == "/healthz":
            return (
                HTTPStatus.OK,
                {
                    "status": "ok",
                    "engine": "tariff_rag_engine",
                    "journal_mode": self.service.db.journal_mode(),
                    "chain_version_digest": self.service.chain.current_chain_version_digest(),
                    "acl_epoch_digest": self.service.acl.current_acl_epoch_digest(),
                    "ruling_count": len(self.service.chain.list_all_rulings()),
                },
            )

        if verb == "GET" and path == "/routes":
            return (HTTPStatus.OK, {"routes": list(ROUTE_TABLE)})

        if verb == "GET" and path == "/api/rulings":
            rulings = self.service.chain.list_all_rulings()
            return (
                HTTPStatus.OK,
                {
                    "chain_version_digest": self.service.chain.current_chain_version_digest(),
                    "count": len(rulings),
                    "rulings": [r.to_dict() for r in rulings],
                },
            )

        if verb == "POST" and path == "/api/rulings":
            probe_ts = body.get("probe_query_ts")
            try:
                result = self.service.chain.register_ruling_with_receipt(
                    body, probe_query_ts=str(probe_ts) if probe_ts else None
                )
                return (
                    HTTPStatus.CREATED,
                    {
                        "ruling": result.record.to_dict() if result.record else None,
                        "receipt": result.receipt.to_dict(),
                        "chain_version_digest": self.service.chain.current_chain_version_digest(),
                    },
                )
            except (SupersessionCycleError, EffectiveWindowOverlapError) as exc:
                return (HTTPStatus.CONFLICT, {"error": type(exc).__name__, "detail": str(exc)})
            except RulingIdentifierConflictError as exc:
                return (
                    HTTPStatus.CONFLICT,
                    {
                        "error": type(exc).__name__,
                        "detail": str(exc),
                        "receipt": self.service.chain.build_rejection_receipt(
                            "REGISTER_RULING",
                            str(body.get("ruling_id", "")),
                            checked_at=str(probe_ts) if probe_ts else utc_now_iso(),
                            rejection_code="IDENTIFIER_ALREADY_EXISTS",
                            detail=str(exc),
                        ).to_dict(),
                    },
                )
            except SupersessionTargetNotFoundError as exc:
                return (
                    HTTPStatus.UNPROCESSABLE_ENTITY,
                    {
                        "error": type(exc).__name__,
                        "detail": str(exc),
                        "receipt": self.service.chain.build_rejection_receipt(
                            "REGISTER_RULING",
                            str(body.get("ruling_id", "")),
                            checked_at=str(probe_ts) if probe_ts else utc_now_iso(),
                            rejection_code="SUPERSESSION_TARGET_NOT_FOUND",
                            detail=str(exc),
                        ).to_dict(),
                    },
                )
            except (KeyError, ValueError) as exc:
                return (HTTPStatus.BAD_REQUEST, {"error": type(exc).__name__, "detail": str(exc)})

        if verb == "GET" and path == "/api/rulings/history":
            ruling_id = query_params.get("ruling_id", [""])[0]
            if not ruling_id:
                return (HTTPStatus.BAD_REQUEST, {"error": "MissingParameter", "detail": "ruling_id"})
            return (
                HTTPStatus.OK,
                {
                    "ruling_id": ruling_id,
                    "events": self.service.chain.list_ruling_history(ruling_id),
                },
            )

        if verb == "POST" and path == "/api/rulings/abolish":
            probe_ts = body.get("probe_query_ts") or body.get("abolished_at")
            try:
                result = self.service.chain.abolish_ruling_with_receipt(
                    ruling_id=str(body["ruling_id"]),
                    expected_version=int(body["expected_version"]),
                    abolished_at=str(body["abolished_at"]),
                    successor_ruling=body.get("successor_ruling"),
                    probe_query_ts=str(probe_ts) if probe_ts else None,
                )
                return (
                    HTTPStatus.OK,
                    {
                        "abolished_ruling": result.record.to_dict() if result.record else None,
                        "successor_ruling": result.created_successor.to_dict()
                        if result.created_successor
                        else None,
                        "receipt": result.receipt.to_dict(),
                        "chain_version_digest": result.receipt.chain_version_digest,
                    },
                )
            except RulingNotFoundError as exc:
                return (HTTPStatus.NOT_FOUND, {"error": type(exc).__name__, "detail": str(exc)})
            except (
                SupersessionCycleError,
                EffectiveWindowOverlapError,
                StaleRulingVersionError,
                RulingStateTransitionError,
                RulingIdentifierConflictError,
            ) as exc:
                return (HTTPStatus.CONFLICT, {"error": type(exc).__name__, "detail": str(exc)})
            except SupersessionTargetNotFoundError as exc:
                return (HTTPStatus.UNPROCESSABLE_ENTITY, {"error": type(exc).__name__, "detail": str(exc)})
            except (KeyError, ValueError) as exc:
                return (HTTPStatus.BAD_REQUEST, {"error": type(exc).__name__, "detail": str(exc)})

        if verb == "POST" and path == "/api/rulings/restore":
            try:
                result = self.service.chain.restore_ruling_with_receipt(
                    ruling_id=str(body["ruling_id"]),
                    expected_version=int(body["expected_version"]),
                    probe_query_ts=str(body["probe_query_ts"]) if body.get("probe_query_ts") else None,
                )
                return (
                    HTTPStatus.OK,
                    {
                        "restored_ruling": result.record.to_dict() if result.record else None,
                        "receipt": result.receipt.to_dict(),
                        "chain_version_digest": result.receipt.chain_version_digest,
                    },
                )
            except RulingNotFoundError as exc:
                return (HTTPStatus.NOT_FOUND, {"error": type(exc).__name__, "detail": str(exc)})
            except (
                StaleRulingVersionError,
                RulingStateTransitionError,
                EffectiveWindowOverlapError,
            ) as exc:
                return (HTTPStatus.CONFLICT, {"error": type(exc).__name__, "detail": str(exc)})
            except RulingRestoreWindowUnrecoverableError as exc:
                return (HTTPStatus.UNPROCESSABLE_ENTITY, {"error": type(exc).__name__, "detail": str(exc)})
            except (KeyError, ValueError) as exc:
                return (HTTPStatus.BAD_REQUEST, {"error": type(exc).__name__, "detail": str(exc)})

        if verb == "GET" and path == "/api/acl/grants":
            grants = self.service.acl.list_grants()
            return (
                HTTPStatus.OK,
                {
                    "acl_epoch_digest": self.service.acl.current_acl_epoch_digest(),
                    "count": len(grants),
                    "grants": [g.to_dict() for g in grants],
                },
            )

        if verb == "POST" and path == "/api/acl/grants":
            probe_ts = body.get("probe_query_ts")
            try:
                result = self.service.acl.register_grant_with_receipt(
                    body,
                    expected_revision=int(body["expected_revision"])
                    if body.get("expected_revision") is not None
                    else None,
                    probe_query_ts=str(probe_ts) if probe_ts else None,
                )
                return (
                    HTTPStatus.CREATED,
                    {
                        "grant": result.grant.to_dict() if result.grant else None,
                        "receipt": result.receipt.to_dict(),
                        "acl_epoch_digest": self.service.acl.current_acl_epoch_digest(),
                    },
                )
            except RevokedGrantReRegistrationError as exc:
                return (
                    HTTPStatus.CONFLICT,
                    {
                        "error": type(exc).__name__,
                        "detail": str(exc),
                        "receipt": self.service.acl.build_rejection_receipt(
                            "REGISTER_GRANT",
                            str(body.get("grant_id", "")),
                            checked_at=str(probe_ts) if probe_ts else utc_now_iso(),
                            rejection_code="GRANT_REVOKED_REQUIRES_EXPLICIT_RESTORE",
                            detail=str(exc),
                        ).to_dict(),
                    },
                )
            except StaleAclRevisionError as exc:
                return (HTTPStatus.CONFLICT, {"error": type(exc).__name__, "detail": str(exc)})
            except (InvalidGrantWindowError, KeyError, ValueError) as exc:
                return (HTTPStatus.BAD_REQUEST, {"error": type(exc).__name__, "detail": str(exc)})

        if verb == "POST" and path == "/api/acl/revoke":
            grant_id = str(body["grant_id"])
            expected_revision = (
                int(body["expected_revision"]) if body.get("expected_revision") is not None else None
            )
            probe_ts = body.get("probe_query_ts")
            try:
                result = self.service.acl.revoke_grant_with_receipt(
                    grant_id,
                    expected_revision=expected_revision,
                    probe_query_ts=str(probe_ts) if probe_ts else None,
                )
            except StaleAclRevisionError as exc:
                return (HTTPStatus.CONFLICT, {"error": type(exc).__name__, "detail": str(exc)})
            except (KeyError, ValueError) as exc:
                return (HTTPStatus.BAD_REQUEST, {"error": type(exc).__name__, "detail": str(exc)})
            if result is None:
                return (HTTPStatus.NOT_FOUND, {"error": "GrantNotFoundOrAlreadyRevoked", "grant_id": grant_id})
            return (
                HTTPStatus.OK,
                {
                    "grant_id": grant_id,
                    "revoked": True,
                    "receipt": result.receipt.to_dict(),
                    "acl_epoch_digest": result.receipt.acl_epoch_digest,
                },
            )

        if verb == "POST" and path == "/api/acl/restore":
            grant_id = str(body["grant_id"])
            expected_revision = (
                int(body["expected_revision"]) if body.get("expected_revision") is not None else None
            )
            probe_ts = body.get("probe_query_ts")
            try:
                result = self.service.acl.restore_grant_with_receipt(
                    grant_id,
                    expected_revision=expected_revision,
                    probe_query_ts=str(probe_ts) if probe_ts else None,
                )
                return (
                    HTTPStatus.OK,
                    {
                        "grant": result.grant.to_dict() if result.grant else None,
                        "receipt": result.receipt.to_dict(),
                        "acl_epoch_digest": result.receipt.acl_epoch_digest,
                    },
                )
            except GrantNotFoundError as exc:
                return (HTTPStatus.NOT_FOUND, {"error": type(exc).__name__, "detail": str(exc)})
            except StaleAclRevisionError as exc:
                return (HTTPStatus.CONFLICT, {"error": type(exc).__name__, "detail": str(exc)})
            except (KeyError, ValueError) as exc:
                return (HTTPStatus.BAD_REQUEST, {"error": type(exc).__name__, "detail": str(exc)})

        if verb == "GET" and path == "/api/acl/history":
            grant_id = query_params.get("grant_id", [""])[0]
            if not grant_id:
                return (HTTPStatus.BAD_REQUEST, {"error": "MissingParameter", "detail": "grant_id"})
            return (
                HTTPStatus.OK,
                {
                    "grant_id": grant_id,
                    "events": self.service.acl.list_grant_history(grant_id),
                },
            )

        if verb == "POST" and path == "/api/consult":
            try:
                slip = self.service.consult_and_record(body)
                return (HTTPStatus.OK, {"reply_slip": slip.to_dict()})
            except (KeyError, ValueError) as exc:
                return (HTTPStatus.BAD_REQUEST, {"error": type(exc).__name__, "detail": str(exc)})

        if verb == "GET" and path == "/api/ledger":
            limit = int(query_params.get("limit", ["50"])[0])
            slips = self.service.list_reply_slips(limit=limit)
            return (
                HTTPStatus.OK,
                {"count": len(slips), "records": [s.to_dict() for s in slips]},
            )

        if verb == "POST" and path == "/api/ledger/export":
            filename = str(body.get("filename", "tariff_reply_ledger.json"))
            safe_name = Path(filename).name
            target = self.export_dir / safe_name
            summary = self.service.export_ledger_json(target, limit=int(body.get("limit", 200)))
            return (HTTPStatus.OK, {"export": summary.to_dict()})

        if verb == "POST" and path == "/api/diagnostics/degraded":
            diagnostics = self.service.run_degraded_diagnostics(self.sample_dir)
            return (HTTPStatus.OK, {"diagnostics": diagnostics})

        return (HTTPStatus.NOT_FOUND, {"error": "NotFound", "path": path, "method": verb})


_DEFAULT_ROUTER: TariffApiRouter | None = None


def dispatch(
    method: str,
    path: str,
    payload: dict[str, Any] | None = None,
    *,
    router: TariffApiRouter | None = None,
) -> tuple[int, dict[str, Any]]:
    """模块级纯分发入口，未传 router 时按环境变量惰性初始化并导入样例数据。"""
    global _DEFAULT_ROUTER
    active_router = router
    if active_router is None:
        if _DEFAULT_ROUTER is None:
            db_file = Path(os.environ.get("TARIFF_RAG_DB", "./data/tariff_rag.sqlite3"))
            svc = CustomsRagLedgerService(db_path=db_file)
            if not svc.chain.list_all_rulings() and _default_sample_dir().is_dir():
                svc.seed_from_sample_dir(_default_sample_dir())
            _DEFAULT_ROUTER = TariffApiRouter(svc)
        active_router = _DEFAULT_ROUTER
    return active_router.dispatch(method, path, payload)


def create_http_server(
    host: str,
    port: int,
    router: TariffApiRouter,
) -> ThreadingHTTPServer:
    """构建绑定指定路由器的 ThreadingHTTPServer 实例。"""

    class TariffRequestHandler(BaseHTTPRequestHandler):
        def _write_json(self, status_code: int, data: dict[str, Any]) -> None:
            encoded = json.dumps(data, ensure_ascii=False, sort_keys=True).encode("utf-8")
            self.send_response(status_code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(encoded)))
            self.end_headers()
            self.wfile.write(encoded)

        def do_GET(self) -> None:  # noqa: N802
            status_code, data = router.dispatch("GET", self.path, None)
            self._write_json(status_code, data)

        def do_POST(self) -> None:  # noqa: N802
            length = int(self.headers.get("Content-Length", "0"))
            raw_body = self.rfile.read(length) if length > 0 else b"{}"
            try:
                parsed_body = json.loads(raw_body.decode("utf-8")) if raw_body.strip() else {}
            except json.JSONDecodeError as exc:
                self._write_json(HTTPStatus.BAD_REQUEST, {"error": "InvalidJSON", "detail": str(exc)})
                return
            status_code, data = router.dispatch("POST", self.path, parsed_body)
            self._write_json(status_code, data)

        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            return

    return ThreadingHTTPServer((host, port), TariffRequestHandler)


def main() -> None:
    parser = argparse.ArgumentParser(description="海关归类裁定对话检索 HTTP API 服务")
    parser.add_argument("--host", default=os.environ.get("TARIFF_RAG_HOST", "0.0.0.0"))
    parser.add_argument("--port", type=int, default=int(os.environ.get("TARIFF_RAG_PORT", "8000")))
    parser.add_argument("--db", type=Path, default=Path(os.environ.get("TARIFF_RAG_DB", "./data/tariff_rag.sqlite3")))
    parser.add_argument("--sample-dir", type=Path, default=_default_sample_dir())
    args = parser.parse_args()

    service = CustomsRagLedgerService(db_path=args.db)
    if not service.chain.list_all_rulings() and args.sample_dir.is_dir():
        service.seed_from_sample_dir(args.sample_dir)
    router = TariffApiRouter(service=service, sample_dir=args.sample_dir)
    server = create_http_server(args.host, args.port, router)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
