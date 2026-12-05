"""Data contracts for M4 thermal route guard and multi-rule embargo arbitration."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


class ThermalRiskTier:
    """Explicit final-ranking thermal risk tiers separating ambient vs cold-chain risk."""

    AMBIENT_LOW_RISK = "AMBIENT_LOW_RISK"
    AMBIENT_ELEVATED = "AMBIENT_ELEVATED"
    AMBIENT_HIGH_RISK_INTERCEPTED = "AMBIENT_HIGH_RISK_INTERCEPTED"
    COLD_CHAIN_PROTECTED = "COLD_CHAIN_PROTECTED"
    COLD_CHAIN_DAMAGE_CONTROLLED = "COLD_CHAIN_DAMAGE_CONTROLLED"
    CUMULATIVE_HARD_CAP = "CUMULATIVE_HARD_CAP"
    TELEMETRY_QUARANTINED = "TELEMETRY_QUARANTINED"


@dataclass(frozen=True)
class ThermalHeatExposure:
    """Per-lot cumulative in-transit heat-dose record persisted for batch audit."""

    route_code: str
    transit_hours: int
    heat_baseline_c: float
    heat_dose_c_hours: float
    reefer_dose_threshold_c_hours: float
    hard_dose_cap_c_hours: float
    temp_segment_count: int
    profile_source: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "route_code": self.route_code,
            "transit_hours": self.transit_hours,
            "heat_baseline_c": round(self.heat_baseline_c, 4),
            "heat_dose_c_hours": round(self.heat_dose_c_hours, 6),
            "reefer_dose_threshold_c_hours": round(self.reefer_dose_threshold_c_hours, 6),
            "hard_dose_cap_c_hours": round(self.hard_dose_cap_c_hours, 6),
            "temp_segment_count": self.temp_segment_count,
            "profile_source": self.profile_source,
        }


@dataclass(frozen=True)
class ThermalGuardPolicy:
    """Thermal cutoff limits, cumulative heat-dose caps, and sensitive-wine cold-chain rules."""

    default_max_ambient_c: float = 26.0
    reefer_threshold_c: float = 22.0
    hard_embargo_ambient_c: float = 30.0
    min_valid_temp_c: float = -30.0
    max_valid_temp_c: float = 65.0
    cellar_zone_limits_c: dict[str, float] = field(default_factory=dict)
    sensitive_categories: tuple[str, ...] = ()
    heat_baseline_c: float = 18.0
    reefer_heat_dose_c_hours: float = 120.0
    hard_heat_dose_c_hours: float = 240.0
    category_heat_dose_caps_c_hours: dict[str, float] = field(default_factory=dict)

    @classmethod
    def from_dict(cls, data: dict[str, Any] | None) -> "ThermalGuardPolicy":
        raw = data or {}
        zone_limits = {
            str(k): float(v)
            for k, v in (raw.get("cellar_zone_limits_c") or {}).items()
        }
        category_caps = {
            str(k): float(v)
            for k, v in (raw.get("category_heat_dose_caps_c_hours") or {}).items()
        }
        return cls(
            default_max_ambient_c=float(raw.get("default_max_ambient_c", 26.0)),
            reefer_threshold_c=float(raw.get("reefer_threshold_c", 22.0)),
            hard_embargo_ambient_c=float(raw.get("hard_embargo_ambient_c", 30.0)),
            min_valid_temp_c=float(raw.get("min_valid_temp_c", -30.0)),
            max_valid_temp_c=float(raw.get("max_valid_temp_c", 65.0)),
            cellar_zone_limits_c=zone_limits,
            sensitive_categories=tuple(str(x) for x in (raw.get("sensitive_categories") or ())),
            heat_baseline_c=float(raw.get("heat_baseline_c", 18.0)),
            reefer_heat_dose_c_hours=float(raw.get("reefer_heat_dose_c_hours", 120.0)),
            hard_heat_dose_c_hours=float(raw.get("hard_heat_dose_c_hours", 240.0)),
            category_heat_dose_caps_c_hours=category_caps,
        )


@dataclass(frozen=True)
class RouteThermalTelemetry:
    """Live ambient forecast and cold-chain capability for a destination shipping route."""

    route_code: str
    destination_city: str
    ambient_temp: float | None
    temp_unit: str = "C"
    reefer_available: bool = True
    cellar_zone_temps_c: dict[str, float | None] = field(default_factory=dict)
    transit_hours: int = 24
    transit_temp_segments_c: tuple[dict[str, float], ...] = ()

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "RouteThermalTelemetry":
        zone_temps: dict[str, float | None] = {}
        for k, v in (data.get("cellar_zone_temps_c") or {}).items():
            if v is None:
                zone_temps[str(k)] = None
            else:
                try:
                    zone_temps[str(k)] = float(v)
                except (TypeError, ValueError):
                    zone_temps[str(k)] = float("nan")
        raw_amb = data.get("ambient_temp", data.get("ambient_temp_c"))
        amb_val: float | None
        if raw_amb is None:
            amb_val = None
        else:
            try:
                amb_val = float(raw_amb)
            except (TypeError, ValueError):
                amb_val = float("nan")

        raw_segments = data.get(
            "transit_temp_segments_c",
            data.get("transit_temp_segments", data.get("temp_profile_segments")),
        )
        segments: tuple[dict[str, float], ...] = ()
        if isinstance(raw_segments, (list, tuple)):
            normalized: list[dict[str, float]] = []
            for item in raw_segments:
                if not isinstance(item, dict):
                    continue
                temp_raw = item.get("temp_c", item.get("temp"))
                hours_raw = item.get("hours", item.get("duration_hours"))
                try:
                    temp_val = float(temp_raw)
                    hours_val = float(hours_raw)
                except (TypeError, ValueError):
                    temp_val = float("nan")
                    hours_val = float("nan")
                normalized.append({"temp_c": temp_val, "hours": hours_val})
            segments = tuple(normalized)

        return cls(
            route_code=str(data.get("route_code") or data.get("destination_route") or "UNKNOWN-ROUTE"),
            destination_city=str(data.get("destination_city", "Unknown")),
            ambient_temp=amb_val,
            temp_unit=str(data.get("temp_unit", "C")).upper(),
            reefer_available=bool(data.get("reefer_available", True)),
            cellar_zone_temps_c=zone_temps,
            transit_hours=int(data.get("transit_hours", 24)),
            transit_temp_segments_c=segments,
        )


@dataclass(frozen=True)
class RuleConflictTrace:
    """Deterministic conflict resolution record across competing embargo rules (TRAP-19)."""

    lot_id: str
    winning_rule_id: str
    winning_action: str
    winning_priority: int
    matched_rule_ids: tuple[str, ...]
    overridden_rule_ids: tuple[str, ...]
    conflict_detected: bool
    resolution_note: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "lot_id": self.lot_id,
            "winning_rule_id": self.winning_rule_id,
            "winning_action": self.winning_action,
            "winning_priority": self.winning_priority,
            "matched_rule_ids": list(self.matched_rule_ids),
            "overridden_rule_ids": list(self.overridden_rule_ids),
            "conflict_detected": self.conflict_detected,
            "resolution_note": self.resolution_note,
        }


@dataclass(frozen=True)
class GuardedWineCandidate:
    """Wine lot cleared for dispatch (either standard or reefer cold-chain)."""

    lot_id: str
    wine_name: str
    appellation: str
    cellar_zone: str
    fused_score: float
    dispatch_mode: str
    ambient_temp_c: float
    cellar_temp_c: float | None
    conflict_trace: RuleConflictTrace
    heat_exposure: ThermalHeatExposure | None = None
    thermal_risk_tier: str = ThermalRiskTier.AMBIENT_LOW_RISK

    def to_dict(self) -> dict[str, Any]:
        return {
            "lot_id": self.lot_id,
            "wine_name": self.wine_name,
            "appellation": self.appellation,
            "cellar_zone": self.cellar_zone,
            "fused_score": round(self.fused_score, 6),
            "dispatch_mode": self.dispatch_mode,
            "ambient_temp_c": round(self.ambient_temp_c, 2),
            "cellar_temp_c": round(self.cellar_temp_c, 2) if self.cellar_temp_c is not None else None,
            "conflict_trace": self.conflict_trace.to_dict(),
            "heat_exposure": self.heat_exposure.to_dict() if self.heat_exposure is not None else None,
            "thermal_risk_tier": self.thermal_risk_tier,
        }


@dataclass(frozen=True)
class EmbargoInterceptSlip:
    """Formal interception slip emitted for an embargoed or quarantined wine lot."""

    slip_id: str
    lot_id: str
    wine_name: str
    cellar_zone: str
    route_code: str
    freeze_version: int
    policy_hash: str
    action: str
    trigger_rule_id: str
    reason: str
    ambient_temp_c: float | None
    conflict_trace: RuleConflictTrace
    heat_exposure: ThermalHeatExposure | None = None
    thermal_risk_tier: str = ThermalRiskTier.AMBIENT_HIGH_RISK_INTERCEPTED

    def to_dict(self) -> dict[str, Any]:
        return {
            "slip_id": self.slip_id,
            "lot_id": self.lot_id,
            "wine_name": self.wine_name,
            "cellar_zone": self.cellar_zone,
            "route_code": self.route_code,
            "freeze_version": self.freeze_version,
            "policy_hash": self.policy_hash,
            "action": self.action,
            "trigger_rule_id": self.trigger_rule_id,
            "reason": self.reason,
            "ambient_temp_c": round(self.ambient_temp_c, 2) if self.ambient_temp_c is not None else None,
            "conflict_trace": self.conflict_trace.to_dict(),
            "heat_exposure": self.heat_exposure.to_dict() if self.heat_exposure is not None else None,
            "thermal_risk_tier": self.thermal_risk_tier,
        }


@dataclass(frozen=True)
class ThermalGuardReport:
    """Complete output of M4 cold-chain embargo guard preserving lot conservation."""

    query_id: str
    route_code: str
    freeze_version: int
    policy_hash: str
    input_candidate_count: int
    eligible_candidates: tuple[GuardedWineCandidate, ...]
    intercepted_slips: tuple[EmbargoInterceptSlip, ...]
    conflict_count: int
    telemetry_quarantined: bool
    telemetry_error: str | None = None
    max_heat_dose_c_hours: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        return {
            "query_id": self.query_id,
            "route_code": self.route_code,
            "freeze_version": self.freeze_version,
            "policy_hash": self.policy_hash,
            "input_candidate_count": self.input_candidate_count,
            "eligible_count": len(self.eligible_candidates),
            "intercepted_count": len(self.intercepted_slips),
            "conflict_count": self.conflict_count,
            "telemetry_quarantined": self.telemetry_quarantined,
            "telemetry_error": self.telemetry_error,
            "max_heat_dose_c_hours": round(self.max_heat_dose_c_hours, 6),
            "eligible_candidates": [c.to_dict() for c in self.eligible_candidates],
            "intercepted_slips": [s.to_dict() for s in self.intercepted_slips],
        }
