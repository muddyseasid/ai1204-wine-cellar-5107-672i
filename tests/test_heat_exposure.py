"""Unit tests for M4 cumulative in-transit heat-dose guard and ambient/cold-chain risk tiers."""

from __future__ import annotations

import unittest

from wine_cellar_recall.cellar_score_fuser.contracts import FusedWineCandidate
from wine_cellar_recall.stock_freeze_sync.contracts import (
    FreezeManifestSnapshot,
    ThermalEmbargoRule,
)
from wine_cellar_recall.thermal_ship_guard.contracts import (
    RouteThermalTelemetry,
    ThermalGuardPolicy,
    ThermalRiskTier,
)
from wine_cellar_recall.thermal_ship_guard.embargo_arbiter import evaluate_thermal_guard
from wine_cellar_recall.thermal_ship_guard.heat_exposure import (
    compute_heat_exposure,
    parse_transit_segments,
    segment_heat_dose_hours,
    validate_segment_ranges,
)


def _policy() -> ThermalGuardPolicy:
    return ThermalGuardPolicy(
        default_max_ambient_c=26.0,
        reefer_threshold_c=22.0,
        hard_embargo_ambient_c=30.0,
        min_valid_temp_c=-30.0,
        max_valid_temp_c=65.0,
        cellar_zone_limits_c={
            "BURGUNDY_VAULT_A": 15.0,
            "BORDEAUX_VAULT_B": 16.5,
            "CHAMPAGNE_CHILL_C": 12.0,
        },
        sensitive_categories=("grand_cru_burgundy", "vintage_champagne"),
        heat_baseline_c=18.0,
        reefer_heat_dose_c_hours=120.0,
        hard_heat_dose_c_hours=240.0,
        category_heat_dose_caps_c_hours={"grand_cru_burgundy": 150.0},
    )


def _candidate(lot_id: str, zone: str) -> FusedWineCandidate:
    return FusedWineCandidate(
        lot_id=lot_id,
        wine_name=f"Wine {lot_id}",
        appellation="Test Appellation",
        cellar_zone=zone,
        fused_score=0.85,
        lexical_rank=1,
        terroir_rank=1,
        lexical_quantile=1.0,
        terroir_quantile=1.0,
        provenance_quantile=1.0,
        source_channels=("lexical", "terroir"),
    )


def _empty_snap() -> FreezeManifestSnapshot:
    return FreezeManifestSnapshot("m", 1, "h1", (), "ops", "2026-07-01T00:00:00Z")


class TestHeatDoseMath(unittest.TestCase):
    def test_flat_profile_integrates_degree_hours_above_baseline(self) -> None:
        tel = RouteThermalTelemetry(
            "SH-LONG",
            "Wuhan",
            24.0,
            "C",
            True,
            transit_hours=30,
        )
        exposure = compute_heat_exposure(tel, _policy(), ambient_c=24.0, lot_category="standard_fine_wine")
        # (24 - 18) * 30 = 180 degree-hours.
        self.assertAlmostEqual(exposure.heat_dose_c_hours, 180.0, places=6)
        self.assertEqual(exposure.transit_hours, 30)
        self.assertEqual(exposure.profile_source, "AMBIENT_FLAT_FALLBACK")
        self.assertEqual(exposure.hard_dose_cap_c_hours, 240.0)

    def test_segment_profile_sums_each_segment_independently(self) -> None:
        segments = (
            {"temp_c": 20.0, "hours": 6},
            {"temp_c": 28.0, "hours": 12},
            {"temp_c": 15.0, "hours": 6},
        )
        tel = RouteThermalTelemetry(
            "SH-SEG",
            "Chengdu",
            24.0,
            "C",
            True,
            transit_hours=24,
            transit_temp_segments_c=segments,
        )
        exposure = compute_heat_exposure(tel, _policy(), ambient_c=24.0, lot_category="standard_fine_wine")
        # 6*2 + 12*10 + 0 = 132 degree-hours.
        self.assertAlmostEqual(exposure.heat_dose_c_hours, 132.0, places=6)
        self.assertEqual(exposure.temp_segment_count, 3)
        self.assertEqual(exposure.profile_source, "SEGMENT_PROFILE")

    def test_below_baseline_segments_contribute_zero(self) -> None:
        self.assertEqual(segment_heat_dose_hours(12.0, 10.0, 18.0), 0.0)
        self.assertAlmostEqual(segment_heat_dose_hours(20.0, 5.0, 18.0), 10.0, places=6)

    def test_sensitive_category_uses_stricter_cap(self) -> None:
        tel = RouteThermalTelemetry("SH-X", "X", 24.0, "C", True, transit_hours=20)
        exposure = compute_heat_exposure(
            tel, _policy(), ambient_c=24.0, lot_category="grand_cru_burgundy"
        )
        self.assertEqual(exposure.hard_dose_cap_c_hours, 150.0)

    def test_segment_parser_rejects_dirty_inputs(self) -> None:
        segments, err = parse_transit_segments([{"temp_c": "hot", "hours": 4}])
        self.assertIsNotNone(err)
        self.assertEqual(segments, ())

        segments2, err2 = parse_transit_segments([{"temp_c": 22.0, "hours": -3.0}])
        self.assertIsNotNone(err2)

        ok_segments, ok_err = parse_transit_segments([{"temp_c": 22.0, "hours": 4.0}])
        self.assertIsNone(ok_err)
        self.assertEqual(len(ok_segments), 1)

    def test_segment_range_validation_enforces_physical_bounds(self) -> None:
        policy = _policy()
        bad = ({"temp_c": 90.0, "hours": 2.0},)
        self.assertIsNotNone(validate_segment_ranges(bad, policy))
        good = ({"temp_c": 24.0, "hours": 2.0},)
        self.assertIsNone(validate_segment_ranges(good, policy))


class TestCumulativeGuardDecisions(unittest.TestCase):
    def test_same_ambient_short_haul_passes_but_long_haul_requires_reefer(self) -> None:
        """Equal 24C ambient: short haul stays standard, long haul accumulates into reefer tier."""
        snap = _empty_snap()
        cand = _candidate("LOT-BDX-1", "BORDEAUX_VAULT_B")
        short_tel = RouteThermalTelemetry("SH-HZ-EAST", "Hangzhou", 24.0, "C", True, transit_hours=6)
        long_tel = RouteThermalTelemetry("SH-CD-WEST", "Chengdu", 24.0, "C", True, transit_hours=36)

        short_rep = evaluate_thermal_guard("Q-SHORT", [cand], short_tel, snap, _policy())
        long_rep = evaluate_thermal_guard("Q-LONG", [cand], long_tel, snap, _policy())

        # Short: 36 degree-hours -> only the ambient reefer threshold (22C) rule fires.
        self.assertEqual(len(short_rep.eligible_candidates), 1)
        self.assertEqual(short_rep.eligible_candidates[0].dispatch_mode, "REEFER_COLD_CHAIN")
        # Long: 216 degree-hours >= 120 reefer-dose line, still under 240 hard cap.
        self.assertEqual(len(long_rep.eligible_candidates), 1)
        long_cand = long_rep.eligible_candidates[0]
        self.assertEqual(long_cand.dispatch_mode, "REEFER_COLD_CHAIN")
        self.assertEqual(long_cand.conflict_trace.winning_rule_id, "SYS-CUMULATIVE-HEAT-REEFER")
        self.assertAlmostEqual(long_cand.heat_exposure.heat_dose_c_hours, 216.0, places=6)
        self.assertEqual(long_cand.thermal_risk_tier, ThermalRiskTier.COLD_CHAIN_PROTECTED)

    def test_cumulative_hard_cap_forces_reefer_when_available(self) -> None:
        snap = _empty_snap()
        cand = _candidate("LOT-BDX-2", "BORDEAUX_VAULT_B")
        # 28C ambient over 30h flat: (28-18)*30 = 300 >= 240 hard cap, reefer available.
        tel = RouteThermalTelemetry("SH-GZ-SOUTH", "Guangzhou", 28.0, "C", True, transit_hours=30)
        rep = evaluate_thermal_guard("Q-CAP", [cand], tel, snap, _policy())
        self.assertEqual(len(rep.eligible_candidates), 1)
        winner = rep.eligible_candidates[0]
        self.assertEqual(winner.conflict_trace.winning_rule_id, "SYS-CUMULATIVE-HEAT-CAP-REEFER")
        self.assertEqual(winner.dispatch_mode, "REEFER_COLD_CHAIN")
        self.assertEqual(winner.thermal_risk_tier, ThermalRiskTier.COLD_CHAIN_DAMAGE_CONTROLLED)

    def test_cumulative_hard_cap_without_reefer_hard_embargoes(self) -> None:
        snap = _empty_snap()
        cand = _candidate("LOT-BDX-3", "BORDEAUX_VAULT_B")
        tel = RouteThermalTelemetry(
            "SH-GZ-SOUTH", "Guangzhou", 28.0, "C", reefer_available=False, transit_hours=30
        )
        rep = evaluate_thermal_guard("Q-NOREEFER-CAP", [cand], tel, snap, _policy())
        self.assertEqual(len(rep.intercepted_slips), 1)
        slip = rep.intercepted_slips[0]
        self.assertEqual(slip.trigger_rule_id, "SYS-CUMULATIVE-HEAT-CAP-EMBARGO")
        self.assertEqual(slip.action, "HARD_EMBARGO")
        self.assertEqual(slip.thermal_risk_tier, ThermalRiskTier.CUMULATIVE_HARD_CAP)
        self.assertIsNotNone(slip.heat_exposure)

    def test_sensitive_lower_cap_blocks_long_haul_before_generic_cap(self) -> None:
        """Grand cru cap 150 is reached at 25h @24C while generic lots would still pass."""
        snap = _empty_snap()
        sensitive = _candidate("LOT-GC", "BURGUNDY_VAULT_A")
        tel = RouteThermalTelemetry("SH-CD-WEST", "Chengdu", 24.0, "C", True, transit_hours=26)
        rep = evaluate_thermal_guard(
            "Q-SENS",
            [sensitive],
            tel,
            snap,
            _policy(),
            lot_categories={"LOT-GC": "grand_cru_burgundy"},
        )
        # Dose = 156 >= 150 sensitive hard cap -> forced reefer (available).
        self.assertEqual(len(rep.eligible_candidates), 1)
        self.assertEqual(
            rep.eligible_candidates[0].conflict_trace.winning_rule_id,
            "SYS-CUMULATIVE-HEAT-CAP-REEFER",
        )
        self.assertEqual(
            rep.eligible_candidates[0].heat_exposure.hard_dose_cap_c_hours, 150.0
        )

    def test_dirty_segment_telemetry_fails_closed_for_all_lots(self) -> None:
        snap = _empty_snap()
        cand = _candidate("LOT-SAFE", "BORDEAUX_VAULT_B")
        tel = RouteThermalTelemetry(
            "SH-BAD",
            "Nowhere",
            22.0,
            "C",
            True,
            transit_temp_segments_c=({"temp_c": 120.0, "hours": 4.0},),
        )
        rep = evaluate_thermal_guard("Q-DIRTY", [cand], tel, snap, _policy())
        self.assertTrue(rep.telemetry_quarantined)
        self.assertEqual(len(rep.eligible_candidates), 0)
        self.assertEqual(len(rep.intercepted_slips), 1)
        self.assertEqual(rep.intercepted_slips[0].trigger_rule_id, "SYS-FAIL-CLOSED-TELEMETRY")
        self.assertEqual(rep.intercepted_slips[0].thermal_risk_tier, ThermalRiskTier.TELEMETRY_QUARANTINED)
        self.assertIn("segment", rep.telemetry_error or "")

    def test_report_tracks_max_heat_dose_across_lots(self) -> None:
        snap = _empty_snap()
        cands = [_candidate("L1", "BORDEAUX_VAULT_B"), _candidate("L2", "BURGUNDY_VAULT_A")]
        tel = RouteThermalTelemetry("SH-MAX", "X", 25.0, "C", True, transit_hours=20)
        rep = evaluate_thermal_guard("Q-MAX", cands, tel, snap, _policy())
        # (25-18)*20 = 140 degree-hours for every lot.
        self.assertAlmostEqual(rep.max_heat_dose_c_hours, 140.0, places=6)

    def test_low_risk_short_cool_route_gets_ambient_low_risk_tier(self) -> None:
        snap = _empty_snap()
        cand = _candidate("LOT-COOL", "BORDEAUX_VAULT_B")
        tel = RouteThermalTelemetry("SH-HZ-EAST", "Hangzhou", 19.0, "C", True, transit_hours=6)
        rep = evaluate_thermal_guard("Q-COOL", [cand], tel, snap, _policy())
        self.assertEqual(len(rep.eligible_candidates), 1)
        winner = rep.eligible_candidates[0]
        self.assertEqual(winner.dispatch_mode, "STANDARD_INSULATED")
        self.assertEqual(winner.thermal_risk_tier, ThermalRiskTier.AMBIENT_LOW_RISK)
        self.assertEqual(winner.heat_exposure.heat_dose_c_hours, 6.0)

    def test_manifest_rule_still_arbitrates_above_cumulative_systems(self) -> None:
        """A committed HARD_EMBARGO manifest rule must still win over cumulative reefer rules."""
        rule = ThermalEmbargoRule(
            "R-MANIFEST-STOP", "SH-CD-WEST", "*", "HARD_EMBARGO", 100, 23.0, "manifest block"
        )
        snap = FreezeManifestSnapshot("m", 1, "h1", (rule,), "ops", "2026-07-01T00:00:00Z")
        cand = _candidate("LOT-M", "BORDEAUX_VAULT_B")
        tel = RouteThermalTelemetry("SH-CD-WEST", "Chengdu", 24.0, "C", True, transit_hours=36)
        rep = evaluate_thermal_guard("Q-MAN", [cand], tel, snap, _policy())
        self.assertEqual(len(rep.intercepted_slips), 1)
        self.assertEqual(rep.intercepted_slips[0].trigger_rule_id, "R-MANIFEST-STOP")


if __name__ == "__main__":
    unittest.main()
