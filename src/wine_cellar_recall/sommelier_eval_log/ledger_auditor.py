"""Conservation invariant verifier, SQLite WAL audit ledger, and atomic JSON exporter."""

from __future__ import annotations

import json
import uuid
from pathlib import Path
from typing import Any

from wine_cellar_recall.cellar_score_fuser.contracts import FusionResult
from wine_cellar_recall.core.cellar_wal_db import (
    CellarWalStore,
    utc_now_iso,
    write_atomic_json,
)
from wine_cellar_recall.ips_vintage_debias.contracts import IpsDebiasReport
from wine_cellar_recall.sommelier_eval_log.contracts import (
    AuditLedgerSummary,
    ConservationAuditCheck,
    SommelierAuditRecord,
)
from wine_cellar_recall.stock_freeze_sync.contracts import FreezeStateToken
from wine_cellar_recall.thermal_ship_guard.contracts import ThermalGuardReport


def build_thermal_risk_ledger(
    guard_report: ThermalGuardReport,
) -> tuple[dict[str, Any], ...]:
    """Assemble a per-lot in-transit thermal risk ledger for batch-by-batch reconciliation."""
    ledger: list[dict[str, Any]] = []
    for cand in guard_report.eligible_candidates:
        exposure = cand.heat_exposure
        ledger.append(
            {
                "lot_id": cand.lot_id,
                "status": "DISPATCHED",
                "dispatch_mode": cand.dispatch_mode,
                "thermal_risk_tier": cand.thermal_risk_tier,
                "trigger_rule_id": cand.conflict_trace.winning_rule_id,
                "heat_exposure": exposure.to_dict() if exposure is not None else None,
            }
        )
    for slip in guard_report.intercepted_slips:
        exposure = slip.heat_exposure
        ledger.append(
            {
                "lot_id": slip.lot_id,
                "status": "EMBARGOED",
                "dispatch_mode": None,
                "thermal_risk_tier": slip.thermal_risk_tier,
                "trigger_rule_id": slip.trigger_rule_id,
                "heat_exposure": exposure.to_dict() if exposure is not None else None,
            }
        )
    return tuple(sorted(ledger, key=lambda item: str(item["lot_id"])))


def verify_lot_conservation(
    fusion_result: FusionResult,
    guard_report: ThermalGuardReport,
    debias_report: IpsDebiasReport,
) -> ConservationAuditCheck:
    """Verify exact set and count conservation across M3 fusion, M4 guard, and M5 debias."""
    recalled_ids = {c.lot_id for c in fusion_result.candidates}
    recommended_ids = {o.lot_id for o in debias_report.ranked_offers}
    overflow_ids = set(debias_report.overflow_lot_ids)
    embargoed_ids = {s.lot_id for s in guard_report.intercepted_slips}

    cleared_union = recommended_ids | overflow_ids
    embargo_leak = tuple(sorted(embargoed_ids & cleared_union))
    rec_overflow_overlap = recommended_ids & overflow_ids
    accounted_union = cleared_union | embargoed_ids

    missing = tuple(sorted(recalled_ids - accounted_union))
    phantom = tuple(sorted(accounted_union - recalled_ids))

    accounted_total = len(recommended_ids) + len(overflow_ids) + len(embargoed_ids)

    # Per-lot in-transit thermal risk ledger must cover every recalled lot exactly once.
    thermal_ledger_lot_ids = {
        item["lot_id"]
        for item in build_thermal_risk_ledger(guard_report)
    }
    thermal_missing = tuple(sorted(recalled_ids - thermal_ledger_lot_ids))
    thermal_reconciliation_ok = (
        len(thermal_missing) == 0
        and len(thermal_ledger_lot_ids - recalled_ids) == 0
        and len(thermal_ledger_lot_ids) == len(recalled_ids)
    )

    conservation_ok = (
        len(embargo_leak) == 0
        and len(rec_overflow_overlap) == 0
        and len(missing) == 0
        and len(phantom) == 0
        and accounted_total == len(recalled_ids)
        and thermal_reconciliation_ok
    )

    return ConservationAuditCheck(
        unique_recalled_count=len(recalled_ids),
        eligible_recommended_count=len(recommended_ids),
        embargo_intercepted_count=len(embargoed_ids),
        overflow_truncated_count=len(overflow_ids),
        accounted_total=accounted_total,
        conservation_ok=conservation_ok,
        embargo_leak_lots=embargo_leak,
        missing_lots=missing,
        phantom_lots=phantom,
        thermal_reconciliation_ok=thermal_reconciliation_ok,
        thermal_missing_lots=thermal_missing,
    )


def build_audit_record(
    fusion_result: FusionResult,
    guard_report: ThermalGuardReport,
    debias_report: IpsDebiasReport,
    run_id: str | None = None,
) -> SommelierAuditRecord:
    """Assemble an immutable audit snapshot binding recommendations and embargo slips."""
    conservation = verify_lot_conservation(fusion_result, guard_report, debias_report)
    resolved_run_id = run_id or f"RUN-{uuid.uuid4().hex[:12].upper()}"
    return SommelierAuditRecord(
        run_id=resolved_run_id,
        query_id=fusion_result.query_id,
        destination_route=guard_report.route_code,
        freeze_version=guard_report.freeze_version,
        policy_hash=guard_report.policy_hash,
        fallback_mode=fusion_result.fallback_mode,
        cache_hit=fusion_result.cache_hit,
        telemetry_quarantined=guard_report.telemetry_quarantined,
        conflict_count=guard_report.conflict_count,
        conservation=conservation,
        recommendations=tuple(o.to_dict() for o in debias_report.ranked_offers),
        embargo_slips=tuple(s.to_dict() for s in guard_report.intercepted_slips),
        thermal_risk_ledger=build_thermal_risk_ledger(guard_report),
        created_at=utc_now_iso(),
    )


class SommelierLedgerRepository:
    """Persists sommelier audit runs in SQLite WAL and exports atomic JSON reports."""

    def __init__(self, store: CellarWalStore) -> None:
        self.store = store

    def save_record(self, record: SommelierAuditRecord) -> None:
        """Persist one audit record inside a SQLite WAL immediate transaction."""
        payload_json = json.dumps(record.to_dict(), ensure_ascii=False, sort_keys=True)
        cons = record.conservation
        with self.store.immediate_transaction() as conn:
            conn.execute(
                """
                INSERT OR REPLACE INTO sommelier_audit_runs (
                    run_id, query_id, destination_route, freeze_version, policy_hash,
                    recalled_count, eligible_count, embargoed_count, overflow_count,
                    conservation_ok, payload_json, created_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    record.run_id,
                    record.query_id,
                    record.destination_route,
                    record.freeze_version,
                    record.policy_hash,
                    cons.unique_recalled_count,
                    cons.eligible_recommended_count,
                    cons.embargo_intercepted_count,
                    cons.overflow_truncated_count,
                    1 if cons.conservation_ok else 0,
                    payload_json,
                    record.created_at,
                ),
            )

    def fetch_recent(self, limit: int = 20) -> list[dict[str, Any]]:
        """Retrieve recent audit run payloads in reverse chronological order."""
        with self.store.read_session() as conn:
            rows = conn.execute(
                """
                SELECT payload_json
                FROM sommelier_audit_runs
                ORDER BY created_at DESC, run_id DESC
                LIMIT ?
                """,
                (max(1, int(limit)),),
            ).fetchall()
        return [json.loads(r["payload_json"]) for r in rows]

    def summarize(
        self,
        current_token: FreezeStateToken | None = None,
    ) -> AuditLedgerSummary:
        """Compute aggregate funnel counts and conservation pass rate from SQLite WAL."""
        with self.store.read_session() as conn:
            agg = conn.execute(
                """
                SELECT
                    COUNT(*) AS total_runs,
                    COALESCE(SUM(conservation_ok), 0) AS pass_cnt,
                    COALESCE(SUM(recalled_count), 0) AS sum_recalled,
                    COALESCE(SUM(eligible_count), 0) AS sum_eligible,
                    COALESCE(SUM(embargoed_count), 0) AS sum_embargoed,
                    COALESCE(SUM(overflow_count), 0) AS sum_overflow,
                    COALESCE(MAX(freeze_version), 0) AS max_ver
                FROM sommelier_audit_runs
                """
            ).fetchone()
            route_rows = conn.execute(
                """
                SELECT destination_route, COUNT(*) AS cnt
                FROM sommelier_audit_runs
                GROUP BY destination_route
                ORDER BY destination_route ASC
                """
            ).fetchall()
            stale_count = 0
            if current_token is not None:
                stale_row = conn.execute(
                    """
                    SELECT COUNT(*) AS stale_cnt
                    FROM sommelier_audit_runs
                    WHERE freeze_version != ? OR policy_hash != ?
                    """,
                    (current_token.version, current_token.policy_hash),
                ).fetchone()
                stale_count = int(stale_row["stale_cnt"]) if stale_row else 0

        total_runs = int(agg["total_runs"]) if agg else 0
        pass_cnt = int(agg["pass_cnt"]) if agg else 0
        pass_rate = (pass_cnt / total_runs) if total_runs > 0 else 1.0
        route_counts = {str(r["destination_route"]): int(r["cnt"]) for r in route_rows}

        return AuditLedgerSummary(
            total_runs=total_runs,
            conservation_pass_count=pass_cnt,
            conservation_pass_rate=pass_rate,
            total_recalled=int(agg["sum_recalled"]) if agg else 0,
            total_recommended=int(agg["sum_eligible"]) if agg else 0,
            total_embargoed=int(agg["sum_embargoed"]) if agg else 0,
            total_overflow=int(agg["sum_overflow"]) if agg else 0,
            latest_freeze_version=int(agg["max_ver"]) if agg else 0,
            route_counts=route_counts,
            current_policy_hash=current_token.policy_hash if current_token is not None else "",
            stale_document_run_count=stale_count,
        )

    def export_report_atomic(self, record: SommelierAuditRecord, output_path: Path | str) -> Path:
        """Write an audit record atomically to disk via temp file + fsync + os.replace."""
        return write_atomic_json(output_path, record.to_dict())
