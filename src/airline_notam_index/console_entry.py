"""CLI entrypoint for low-altitude NOTAM indexing, rollback, and dispatch verification."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Callable, Sequence

from .airspace_grid_store import StaleEpochWriteError
from .dispatch_server import run_http_server
from .index_orchestrator import NotamIndexOrchestrator
from .notam_ledger import StalePlanVersionError
from .runtime_cfg import resolve_runtime_config


def _emit_stdout(data: object) -> None:
    print(json.dumps(data, ensure_ascii=False, indent=2))


def _cmd_listen(args: argparse.Namespace, orch: NotamIndexOrchestrator) -> int:
    run_http_server(
        host=args.host or orch.cfg.bind_addr,
        port=args.port or orch.cfg.listen_port,
        orchestrator=orch,
    )
    return 0


def _cmd_publish(args: argparse.Namespace, orch: NotamIndexOrchestrator) -> int:
    payload = json.loads(Path(args.batch_file).read_text(encoding="utf-8"))
    expected = args.expected_epoch if args.expected_epoch is not None else orch.grid_store.head_epoch()
    result = orch.publish_delta_batch(payload, expected_epoch=expected)
    _emit_stdout(result)
    return 0 if result.get("committed") else 2


def _cmd_rollback(args: argparse.Namespace, orch: NotamIndexOrchestrator) -> int:
    expected = args.expected_epoch if args.expected_epoch is not None else orch.grid_store.head_epoch()
    report = orch.execute_rollback(
        expected_head_epoch=expected,
        issuer=args.issuer,
        target_epoch_id=args.target_epoch,
        faulty_batch_code=args.faulty_batch,
    )
    _emit_stdout(report.as_dict())
    return 0


def _cmd_reassign(args: argparse.Namespace, orch: NotamIndexOrchestrator) -> int:
    try:
        registry = orch.reassign_plan_segments(
            flight_plan_id=args.plan_id,
            new_plan_version=args.version,
            issuer=args.issuer,
        )
    except StalePlanVersionError as exc:
        _emit_stdout(
            {
                "reassigned": False,
                "error": "stale_plan_version",
                "flight_plan_id": exc.flight_plan_id,
                "plan_version": exc.plan_version,
                "current_version": exc.current_version,
            }
        )
        return 2
    _emit_stdout({"reassigned": True, **registry})
    return 0


def _cmd_search(args: argparse.Namespace, orch: NotamIndexOrchestrator) -> int:
    try:
        if args.plan_file:
            plans = json.loads(Path(args.plan_file).read_text(encoding="utf-8"))
            if isinstance(plans, list):
                receipts = orch.query_corridor_batch(plans, epoch_id=args.epoch)
                _emit_stdout({"count": len(receipts), "receipts": [r.as_dict() for r in receipts]})
                return 0
            receipt = orch.query_corridor_plan(plans, epoch_id=args.epoch)
            _emit_stdout(receipt.as_dict())
            return 0

        plan_doc = {
            "flight_plan_id": args.plan_id,
            "dispatcher": args.dispatcher,
            "corridor_grids": [g.strip() for g in args.grids.split(",") if g.strip()],
            "cruise_min_m": args.min_alt,
            "cruise_max_m": args.max_alt,
            "window_start": args.start,
            "window_end": args.end,
            "keywords": args.keywords,
            "plan_version": args.plan_version,
            "request_id": args.request_id,
            "evidence_budget": args.evidence_budget,
        }
        receipt = orch.query_corridor_plan(plan_doc, epoch_id=args.epoch)
        _emit_stdout(receipt.as_dict())
        return 0
    except StalePlanVersionError as exc:
        _emit_stdout(
            {
                "error": "stale_plan_version",
                "flight_plan_id": exc.flight_plan_id,
                "plan_version": exc.plan_version,
                "current_version": exc.current_version,
                "detail": str(exc),
            }
        )
        return 2


def _cmd_dirty_drill(_args: argparse.Namespace, orch: NotamIndexOrchestrator) -> int:
    fixture_file = orch.cfg.fixtures_dir / "dirty_notam_cases.json"
    fixture = json.loads(fixture_file.read_text(encoding="utf-8"))

    mixed_batch = {
        "batch_code": "BATCH-DIRTY-DRILL",
        "issuer": "drill_cli",
        "records": fixture.get("mixed_and_corrupted_records", []),
    }
    head_before = orch.grid_store.head_epoch()
    ingest_res = orch.publish_delta_batch(mixed_batch, expected_epoch=head_before)

    stale_guard: dict[str, object] = {"blocked": False}
    try:
        orch.publish_delta_batch(mixed_batch, expected_epoch=0)
    except StaleEpochWriteError as exc:
        stale_guard = {
            "blocked": True,
            "expected_epoch": exc.expected_epoch,
            "head_epoch": exc.head_epoch,
        }

    empty_receipt = orch.query_corridor_plan(fixture["empty_corridor_query"])
    rollback_rep = None
    if ingest_res.get("committed"):
        rollback_rep = orch.execute_rollback(
            expected_head_epoch=orch.grid_store.head_epoch(),
            issuer="drill_cli",
            faulty_batch_code="BATCH-DIRTY-DRILL",
        ).as_dict()

    _emit_stdout(
        {
            "health": orch.health_summary(),
            "dirty_ingest_result": ingest_res,
            "optimistic_lock_check": stale_guard,
            "empty_corridor_receipt": empty_receipt.as_dict(),
            "rollback_verification": rollback_rep,
        }
    )
    return 0


def _cmd_receipts(args: argparse.Namespace, orch: NotamIndexOrchestrator) -> int:
    if args.receipt_id:
        rec = orch.receipt_log.load_receipt(args.receipt_id)
        if rec is None:
            _emit_stdout({"error": "receipt_not_found", "receipt_id": args.receipt_id})
            return 1
        _emit_stdout(rec.as_dict())
        return 0

    out: dict[str, object] = {
        "health": orch.health_summary(),
        "epochs": [e.as_dict() for e in orch.grid_store.list_epochs()],
        "recent_receipts": orch.receipt_log.recent_summaries(limit=args.limit),
    }
    if args.archive:
        out["archive"] = orch.receipt_log.dump_atomic_archive().as_dict()
    _emit_stdout(out)
    return 0


COMMAND_HANDLERS: dict[str, Callable[[argparse.Namespace, NotamIndexOrchestrator], int]] = {
    "listen": _cmd_listen,
    "publish": _cmd_publish,
    "rollback": _cmd_rollback,
    "reassign": _cmd_reassign,
    "search": _cmd_search,
    "dirty-drill": _cmd_dirty_drill,
    "receipts": _cmd_receipts,
}


def build_cli_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="airline-notam-index",
        description="Low-altitude general aviation NOTAM incremental index and rollback CLI",
    )
    parser.add_argument("--cfg-root", default=None, help="Override config directory")
    parser.add_argument("--state-dir", default=None, help="Override state/export directory")
    parser.add_argument("--ledger-db", default=None, help="Override SQLite WAL ledger file")

    sub = parser.add_subparsers(dest="subcommand", required=True)

    p_listen = sub.add_parser("listen", help="Start HTTP API server")
    p_listen.add_argument("--host", default=None)
    p_listen.add_argument("--port", type=int, default=None)

    p_pub = sub.add_parser("publish", help="Publish an incremental NOTAM batch JSON file")
    p_pub.add_argument("--batch-file", required=True)
    p_pub.add_argument("--expected-epoch", type=int, default=None)

    p_rb = sub.add_parser("rollback", help="Roll back a faulty batch or restore prior epoch")
    p_rb.add_argument("--target-epoch", type=int, default=None)
    p_rb.add_argument("--faulty-batch", default=None)
    p_rb.add_argument("--expected-epoch", type=int, default=None)
    p_rb.add_argument("--issuer", default="cli_dispatcher")

    p_reassign = sub.add_parser(
        "reassign", help="Register flight plan segment reassignment (monotonic plan version)"
    )
    p_reassign.add_argument("--plan-id", required=True)
    p_reassign.add_argument("--version", type=int, required=True)
    p_reassign.add_argument("--issuer", default="cli_dispatcher")

    p_search = sub.add_parser("search", help="Query NOTAMs for a corridor flight plan")
    p_search.add_argument("--plan-file", default=None)
    p_search.add_argument("--plan-id", default="FP-CLI-001")
    p_search.add_argument("--dispatcher", default="DSP-CLI")
    p_search.add_argument("--grids", default="G31N-121E-L01,G31N-121E-L02")
    p_search.add_argument("--min-alt", type=int, default=150)
    p_search.add_argument("--max-alt", type=int, default=700)
    p_search.add_argument("--start", default="2026-12-03T02:30:00Z")
    p_search.add_argument("--end", default="2026-12-03T05:00:00Z")
    p_search.add_argument("--keywords", default="无人机 限飞")
    p_search.add_argument("--plan-version", type=int, default=1)
    p_search.add_argument("--request-id", default="")
    p_search.add_argument("--evidence-budget", type=int, default=0)
    p_search.add_argument("--epoch", type=int, default=None)

    sub.add_parser("dirty-drill", help="Run dirty timezone/truncation/empty-corridor/rollback drill")

    p_rcp = sub.add_parser("receipts", help="Inspect epochs and dispatch receipts")
    p_rcp.add_argument("--receipt-id", default=None)
    p_rcp.add_argument("--limit", type=int, default=15)
    p_rcp.add_argument("--archive", action="store_true")

    return parser


def entrypoint(argv: Sequence[str] | None = None) -> int:
    parser = build_cli_parser()
    parsed = parser.parse_args(argv)
    cfg = resolve_runtime_config(
        cfg_root=parsed.cfg_root,
        state_dir=parsed.state_dir,
        ledger_db=parsed.ledger_db,
    )
    orch = NotamIndexOrchestrator(cfg)
    handler = COMMAND_HANDLERS[parsed.subcommand]
    return handler(parsed, orch)


if __name__ == "__main__":
    sys.exit(entrypoint())
