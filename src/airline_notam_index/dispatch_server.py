"""Table-dispatched ThreadingHTTPServer API for airline_notam_index."""

from __future__ import annotations

import json
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Callable
from urllib.parse import parse_qs, urlparse

from .airspace_grid_store import StaleEpochWriteError
from .delta_segment_builder import SegmentChainCycleError
from .epoch_rollback_ctl import RollbackTargetError
from .index_orchestrator import NotamIndexOrchestrator
from .notam_ledger import StalePlanVersionError

RouteCallable = Callable[[NotamIndexOrchestrator, dict[str, Any], dict[str, list[str]]], tuple[int, dict[str, Any]]]

ROUTE_CATALOG = (
    ("GET", "/healthz", "Service liveness, WAL status, and epoch integrity check"),
    ("GET", "/routes", "Enumerate supported NOTAM HTTP endpoints"),
    ("GET", "/api/v1/epochs", "List committed NOTAM index epochs and rollback history"),
    ("POST", "/api/v1/notams/publish", "Ingest incremental NOTAM batch with optimistic epoch lock"),
    ("POST", "/api/v1/epochs/rollback", "Revert faulty batch or restore prior epoch into new epoch"),
    ("POST", "/api/v1/plans/reassign", "Register flight plan segment reassignment (monotonic version)"),
    ("POST", "/api/v1/corridors/search", "Search active NOTAMs for one low-altitude flight plan"),
    ("POST", "/api/v1/corridors/batch", "Batch-invariant corridor search across multiple plans"),
    ("GET", "/api/v1/receipts", "List recent flight dispatch receipts"),
    ("GET", "/api/v1/receipts/<receipt_id>", "Fetch persisted receipt detail by receipt_id"),
    ("POST", "/api/v1/receipts/archive", "Atomically dump receipt archive JSON with SHA-256"),
)


def _handle_healthz(orch: NotamIndexOrchestrator, _body: dict[str, Any], _qs: dict[str, list[str]]) -> tuple[int, dict[str, Any]]:
    return int(HTTPStatus.OK), {"status": "ok", **orch.health_summary()}


def _handle_routes(_orch: NotamIndexOrchestrator, _body: dict[str, Any], _qs: dict[str, list[str]]) -> tuple[int, dict[str, Any]]:
    return int(HTTPStatus.OK), {
        "routes": [{"method": m, "path": p, "description": d} for m, p, d in ROUTE_CATALOG]
    }


def _handle_list_epochs(orch: NotamIndexOrchestrator, _body: dict[str, Any], _qs: dict[str, list[str]]) -> tuple[int, dict[str, Any]]:
    epochs = [e.as_dict() for e in orch.grid_store.list_epochs()]
    return int(HTTPStatus.OK), {"head_epoch": orch.grid_store.head_epoch(), "epochs": epochs}


def _handle_publish_notams(orch: NotamIndexOrchestrator, body: dict[str, Any], _qs: dict[str, list[str]]) -> tuple[int, dict[str, Any]]:
    expected = int(body["expected_epoch"])
    outcome = orch.publish_delta_batch(body, expected_epoch=expected)
    code = int(HTTPStatus.CREATED) if outcome.get("committed") else int(HTTPStatus.UNPROCESSABLE_ENTITY)
    return code, outcome


def _handle_rollback(orch: NotamIndexOrchestrator, body: dict[str, Any], _qs: dict[str, list[str]]) -> tuple[int, dict[str, Any]]:
    report = orch.execute_rollback(
        expected_head_epoch=int(body["expected_head_epoch"]),
        issuer=str(body.get("issuer", "dispatch_api")),
        target_epoch_id=int(body["target_epoch_id"]) if body.get("target_epoch_id") is not None else None,
        faulty_batch_code=str(body["faulty_batch_code"]) if body.get("faulty_batch_code") else None,
    )
    return int(HTTPStatus.CREATED), report.as_dict()


def _handle_plan_reassign(orch: NotamIndexOrchestrator, body: dict[str, Any], _qs: dict[str, list[str]]) -> tuple[int, dict[str, Any]]:
    registry = orch.reassign_plan_segments(
        flight_plan_id=str(body["flight_plan_id"]),
        new_plan_version=int(body["new_plan_version"]),
        issuer=str(body.get("issuer", "dispatch_api")),
        segment_fingerprint=str(body.get("segment_fingerprint", "")),
    )
    return int(HTTPStatus.OK), registry


def _handle_corridor_search(orch: NotamIndexOrchestrator, body: dict[str, Any], _qs: dict[str, list[str]]) -> tuple[int, dict[str, Any]]:
    epoch_override = int(body["epoch_id"]) if body.get("epoch_id") is not None else None
    receipt = orch.query_corridor_plan(body, epoch_id=epoch_override)
    return int(HTTPStatus.OK), receipt.as_dict()


def _handle_corridor_batch(orch: NotamIndexOrchestrator, body: dict[str, Any], _qs: dict[str, list[str]]) -> tuple[int, dict[str, Any]]:
    plans = body.get("plans")
    if not isinstance(plans, list):
        raise ValueError("'plans' must be a JSON array")
    epoch_override = int(body["epoch_id"]) if body.get("epoch_id") is not None else None
    receipts = orch.query_corridor_batch(plans, epoch_id=epoch_override)
    return int(HTTPStatus.OK), {
        "count": len(receipts),
        "receipts": [r.as_dict() for r in receipts],
    }


def _handle_list_receipts(orch: NotamIndexOrchestrator, _body: dict[str, Any], qs: dict[str, list[str]]) -> tuple[int, dict[str, Any]]:
    limit = int(qs.get("limit", ["20"])[0])
    items = orch.receipt_log.recent_summaries(limit=limit)
    return int(HTTPStatus.OK), {"count": len(items), "receipts": items}


def _handle_archive_receipts(orch: NotamIndexOrchestrator, body: dict[str, Any], _qs: dict[str, list[str]]) -> tuple[int, dict[str, Any]]:
    name = str(body.get("archive_name", "dispatch_receipts_archive.json"))
    summary = orch.receipt_log.dump_atomic_archive(archive_name=name)
    return int(HTTPStatus.OK), summary.as_dict()


DISPATCH_TABLE: dict[tuple[str, str], RouteCallable] = {
    ("GET", "/healthz"): _handle_healthz,
    ("GET", "/routes"): _handle_routes,
    ("GET", "/api/v1/epochs"): _handle_list_epochs,
    ("GET", "/api/v1/receipts"): _handle_list_receipts,
    ("POST", "/api/v1/notams/publish"): _handle_publish_notams,
    ("POST", "/api/v1/epochs/rollback"): _handle_rollback,
    ("POST", "/api/v1/plans/reassign"): _handle_plan_reassign,
    ("POST", "/api/v1/corridors/search"): _handle_corridor_search,
    ("POST", "/api/v1/corridors/batch"): _handle_corridor_batch,
    ("POST", "/api/v1/receipts/archive"): _handle_archive_receipts,
}


class NotamHttpServer(ThreadingHTTPServer):
    """Multi-threaded HTTP server bound to a NotamIndexOrchestrator."""

    allow_reuse_address = True

    def __init__(self, bind_tuple: tuple[str, int], orchestrator: NotamIndexOrchestrator) -> None:
        self.orchestrator = orchestrator
        super().__init__(bind_tuple, NotamDispatchHandler)


class NotamDispatchHandler(BaseHTTPRequestHandler):
    """JSON dispatcher translating HTTP routes and domain errors to clean status codes."""

    server: NotamHttpServer

    def log_message(self, format: str, *args: Any) -> None:
        return

    def _emit(self, code: int, payload: dict[str, Any]) -> None:
        blob = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(blob)))
        self.end_headers()
        self.wfile.write(blob)

    def _decode_request_body(self) -> dict[str, Any]:
        raw_len = int(self.headers.get("Content-Length", "0") or "0")
        if raw_len <= 0:
            return {}
        decoded = json.loads(self.rfile.read(raw_len).decode("utf-8"))
        if not isinstance(decoded, dict):
            raise ValueError("JSON request body must be an object")
        return decoded

    def _dispatch(self, method: str) -> None:
        parsed = urlparse(self.path)
        clean_path = parsed.path.rstrip("/") or "/"
        qs = parse_qs(parsed.query)

        if method == "GET" and clean_path.startswith("/api/v1/receipts/"):
            rcp_id = clean_path.split("/", 4)[-1]
            rec = self.server.orchestrator.receipt_log.load_receipt(rcp_id)
            if rec is None:
                self._emit(int(HTTPStatus.NOT_FOUND), {"error": "receipt_not_found", "receipt_id": rcp_id})
                return
            self._emit(int(HTTPStatus.OK), rec.as_dict())
            return

        handler = DISPATCH_TABLE.get((method, clean_path))
        if handler is None:
            self._emit(int(HTTPStatus.NOT_FOUND), {"error": "unknown_route", "method": method, "path": clean_path})
            return

        try:
            body = self._decode_request_body() if method == "POST" else {}
            status_code, response = handler(self.server.orchestrator, body, qs)
            self._emit(status_code, response)
        except StaleEpochWriteError as exc:
            self._emit(
                int(HTTPStatus.CONFLICT),
                {
                    "error": "stale_epoch_conflict",
                    "expected_epoch": exc.expected_epoch,
                    "head_epoch": exc.head_epoch,
                    "detail": str(exc),
                },
            )
        except StalePlanVersionError as exc:
            self._emit(
                int(HTTPStatus.CONFLICT),
                {
                    "error": "stale_plan_version",
                    "flight_plan_id": exc.flight_plan_id,
                    "plan_version": exc.plan_version,
                    "current_version": exc.current_version,
                    "detail": str(exc),
                },
            )
        except (RollbackTargetError, SegmentChainCycleError) as exc:
            self._emit(int(HTTPStatus.UNPROCESSABLE_ENTITY), {"error": "epoch_state_error", "detail": str(exc)})
        except (KeyError, ValueError, TypeError, json.JSONDecodeError) as exc:
            self._emit(int(HTTPStatus.BAD_REQUEST), {"error": "invalid_request", "detail": str(exc)})

    def do_GET(self) -> None:
        self._dispatch("GET")

    def do_POST(self) -> None:
        self._dispatch("POST")


def run_http_server(host: str, port: int, orchestrator: NotamIndexOrchestrator) -> None:
    srv = NotamHttpServer((host, port), orchestrator)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        srv.server_close()
