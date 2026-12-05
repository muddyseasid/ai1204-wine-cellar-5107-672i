"""In-transit cumulative heat-dose exposure model for long-haul warm routes.

Instantaneous ambient cutoffs (TRAP-25) only describe a single thermometer reading
at dispatch.  A long-haul truck can stay below the instant cutoff for the whole trip
yet accumulate enough degree-hours above the wine-safe storage baseline to spoil a
grand cru.  This module integrates the *cumulative* thermal damage a wine lot is
about to absorb on a route:

    heat_dose_c_hours = Σ_hours max(segment_temp_c - heat_baseline_c, 0)

When only a single ambient reading is available we fall back to a constant profile
spanning ``transit_hours``; when explicit per-segment telemetry exists we integrate
each segment independently.  Any missing/non-finite/out-of-range segment temperature
is reported as invalid so the caller can apply the same fail-closed quarantine used
for bad ambient telemetry.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Any, Sequence

from wine_cellar_recall.thermal_ship_guard.contracts import (
    RouteThermalTelemetry,
    ThermalGuardPolicy,
    ThermalHeatExposure,
    ThermalRiskTier,
)

PROFILE_SOURCE_SEGMENTS = "SEGMENT_PROFILE"
PROFILE_SOURCE_AMBIENT_FLAT = "AMBIENT_FLAT_FALLBACK"


def parse_transit_segments(raw_segments: Any) -> tuple[tuple[dict[str, float], ...], str | None]:
    """Validate raw route temperature segments into normalized (temp_c, hours) dicts.

    Returns ``(segments, error)`` where ``error`` is None on success.  Segment
    temperatures are assumed to already be Celsius telemetry samples; non-numeric,
    non-finite or physically impossible readings produce a fail-closed error.
    """
    if raw_segments is None:
        return (), None
    if not isinstance(raw_segments, (list, tuple)):
        return (), "transit_temp_segments_c_must_be_a_list"

    parsed: list[dict[str, float]] = []
    for idx, item in enumerate(raw_segments):
        if not isinstance(item, dict):
            return (), f"invalid_segment_at_index:{idx}"
        try:
            temp_c = float(item.get("temp_c"))
            hours = float(item.get("hours"))
        except (TypeError, ValueError):
            return (), f"non_numeric_segment_at_index:{idx}"
        if not math.isfinite(temp_c):
            return (), f"non_finite_segment_temp_at_index:{idx}"
        if not math.isfinite(hours) or hours <= 0.0:
            return (), f"invalid_segment_hours_at_index:{idx}"
        parsed.append({"temp_c": temp_c, "hours": hours})

    if not parsed:
        return (), "transit_temp_segments_c_empty"
    return tuple(parsed), None


def validate_segment_ranges(
    segments: Sequence[dict[str, float]],
    policy: ThermalGuardPolicy,
) -> str | None:
    """Check every segment temperature against the physical telemetry bounds."""
    for idx, seg in enumerate(segments):
        temp_c = seg["temp_c"]
        if temp_c < policy.min_valid_temp_c or temp_c > policy.max_valid_temp_c:
            return f"segment_out_of_physical_range:{idx}:{temp_c:.2f}C"
    return None


def segment_heat_dose_hours(
    temp_c: float,
    hours: float,
    heat_baseline_c: float,
) -> float:
    """Degree-hours above the safe baseline for one constant-temperature segment."""
    excess = temp_c - heat_baseline_c
    if excess <= 0.0 or not math.isfinite(excess) or not math.isfinite(hours):
        return 0.0
    return excess * max(0.0, hours)


def compute_heat_exposure(
    telemetry: RouteThermalTelemetry,
    policy: ThermalGuardPolicy,
    ambient_c: float,
    lot_category: str,
) -> ThermalHeatExposure:
    """Integrate cumulative in-transit heat dose and the category-aware hard cap."""
    baseline = policy.heat_baseline_c
    reefer_dose_limit = policy.reefer_heat_dose_c_hours
    hard_dose_limit = policy.category_heat_dose_caps_c_hours.get(
        lot_category,
        policy.hard_heat_dose_c_hours,
    )

    raw_segments = telemetry.transit_temp_segments_c
    if raw_segments:
        profile_source = PROFILE_SOURCE_SEGMENTS
        transit_hours = sum(float(seg["hours"]) for seg in raw_segments)
        heat_dose = sum(
            segment_heat_dose_hours(float(seg["temp_c"]), float(seg["hours"]), baseline)
            for seg in raw_segments
        )
        segment_count = len(raw_segments)
    else:
        profile_source = PROFILE_SOURCE_AMBIENT_FLAT
        transit_hours = max(0, int(telemetry.transit_hours))
        heat_dose = segment_heat_dose_hours(ambient_c, float(transit_hours), baseline)
        segment_count = 1

    return ThermalHeatExposure(
        route_code=telemetry.route_code,
        transit_hours=transit_hours,
        heat_baseline_c=baseline,
        heat_dose_c_hours=round(heat_dose, 6),
        reefer_dose_threshold_c_hours=reefer_dose_limit,
        hard_dose_cap_c_hours=hard_dose_limit,
        temp_segment_count=segment_count,
        profile_source=profile_source,
    )


def classify_thermal_risk_tier(
    exposure: ThermalHeatExposure,
    dispatch_mode: str,
    intercepted: bool,
) -> str:
    """Map heat dose + final dispatch decision onto an explicit ambient/cold-chain tier."""
    dose = exposure.heat_dose_c_hours
    if intercepted:
        if dose >= exposure.hard_dose_cap_c_hours:
            return ThermalRiskTier.CUMULATIVE_HARD_CAP
        return ThermalRiskTier.AMBIENT_HIGH_RISK_INTERCEPTED
    if dispatch_mode == "REEFER_COLD_CHAIN":
        if dose >= exposure.hard_dose_cap_c_hours:
            return ThermalRiskTier.COLD_CHAIN_DAMAGE_CONTROLLED
        return ThermalRiskTier.COLD_CHAIN_PROTECTED
    if dose >= exposure.reefer_dose_threshold_c_hours:
        return ThermalRiskTier.AMBIENT_ELEVATED
    return ThermalRiskTier.AMBIENT_LOW_RISK
