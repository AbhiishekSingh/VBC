"""Regression tests for the scoring engines.

The fixture assertions are a contract, not a convenience. If one fails,
the correct response is to ask whether the scoring change was intended and
what it does to vendors already on file — never to update the expected
number so the suite goes green.
"""

from __future__ import annotations

import pytest

from app.catalog.manual_fields import TEMPLATES_BY_ID
from app.catalog.scan import SCAN_PARAMETERS, BEST_ACHIEVABLE_ALL
from app.catalog.risk import RISK_RULES
from app.domain.scoring import score_risk, score_scan, score_surveillance
from app.domain.types import CheckResult, CheckStatus, Pillar, RuleState
from app.tests import fixtures as fx


# =====================================================================
# The three seeded vendors
# =====================================================================


class TestAzahanFixture:
    """Unincorporated proprietorship. Passes on 6 of 18 — the thin audit."""

    def test_scan_totals(self):
        s = score_scan(fx.AZAHAN_SCAN)
        assert s.weighted == 0.70
        assert s.best == 1.00
        assert s.pct == 70.0
        assert s.applicable == 5
        assert s.passed is True
        assert s.verdict == "Positive for Onboarding"

    def test_a_high_percentage_built_on_almost_nothing(self):
        """70% sounds comfortable. It is five parameters out of eighteen.

        This is the fixture's whole purpose: the headline number is fine and
        the audit behind it is thin, which is why `coverage_note` travels with
        every score and why the default policy gates this vendor to senior
        review rather than trusting the percentage.
        """
        s = score_scan(fx.AZAHAN_SCAN)
        assert s.pct == 70.0
        assert s.applicable == 5
        assert s.passed is True

    def test_coverage_note_exposes_the_thinness(self):
        s = score_scan(fx.AZAHAN_SCAN)
        assert s.coverage_note == "70.0% achieved, based on 5 of 18 parameters"

    def test_risk_band(self):
        r = score_risk(fx.AZAHAN_CHECKS, fx.AZAHAN_SELECTED)
        assert r.score == 50
        assert r.band.label == "DEEP REVIEW"


class TestMeridianFixture:
    """The healthy case. 14 of 18 applicable."""

    def test_scan_totals(self):
        s = score_scan(fx.MERIDIAN_SCAN)
        assert s.weighted == 3.50
        assert s.best == 3.90
        assert s.pct == 89.7
        assert s.applicable == 14
        assert s.passed is True

    def test_risk_band(self):
        r = score_risk(fx.MERIDIAN_CHECKS, fx.MERIDIAN_SELECTED)
        assert r.score == 95
        assert r.band.label == "APPROVE"

    def test_open_charge_costs_points_despite_overall_pass(self):
        r = score_risk(fx.MERIDIAN_CHECKS, fx.MERIDIAN_SELECTED)
        charge_rule = next(l for l in r.ledger if l.id == "r7")
        assert charge_rule.applied is True
        assert charge_rule.points == -15

    def test_surveillance_passes(self):
        sv = score_surveillance(fx.MERIDIAN_SURVEILLANCE)
        assert sv.passed is True
        assert sv.verdict == "Positive"
        assert sv.scan_value == "Positive"


class TestKaveriFixture:
    """Suspended GSTIN, surfaced only by a manual entry."""

    def test_scan_totals(self):
        s = score_scan(fx.KAVERI_SCAN)
        assert s.weighted == 0.40
        assert s.best == 1.10
        assert s.pct == 36.4
        assert s.applicable == 6
        assert s.passed is False
        assert s.verdict == "Negative for Onboarding"

    def test_risk_band(self):
        r = score_risk(fx.KAVERI_CHECKS, fx.KAVERI_SELECTED)
        assert r.score == 30
        assert r.band.label == "REJECT"

    def test_manual_gst_entry_lowers_the_score(self):
        """The hand-checked suspension moves Kaveri from 40.0% to 36.4%.

        NOTE — this contradicts §6 of the project handoff, which states the
        vendor "scored 62.5% and passed" without the manual entry. That
        figure belongs to an earlier build (§18.1 says as much) and does not
        reproduce against the signed-off v2 data. On the current fixtures
        Kaveri fails in every configuration:

            C4 = "Yes" (suspended, as shipped)   0.40 / 1.10   36.4%  FAIL
            C4 removed entirely                  0.40 / 1.00   40.0%  FAIL
            C4 = "No"  (had GST been active)     0.50 / 1.10   45.5%  FAIL

        The manual-field module is still doing real work here — it records
        a disqualifying fact that no configured check can see, and it moves
        the score in the right direction. But on this vendor it deepens an
        existing failure rather than causing one, and the client should not
        be shown the 62.5% flip as evidence.
        """
        without = score_scan(fx.KAVERI_SCAN_WITHOUT_MANUAL_GST)
        assert without.pct == 40.0
        assert without.passed is False

        with_entry = score_scan(fx.KAVERI_SCAN)
        assert with_entry.pct == 36.4
        assert with_entry.passed is False

        assert with_entry.pct < without.pct

    def test_suspension_now_has_a_sourced_feed(self):
        """C4 used to be reachable only through a manual entry.

        This fixture is the argument for the FinAGG integration: Kaveri's
        suspended GSTIN was invisible to every configured check, so a human
        had to notice it or the vendor passed at 62.5%. The GST search call
        now feeds C4 directly.

        The manual-field template stays. A vendor whose GSTIN the API
        cannot resolve still needs a route in, and an analyst-stated fact
        remains distinguishable from a sourced one in the report.
        """
        from app.catalog.checks import check
        from app.catalog.scan import scan_parameter

        assert scan_parameter("C4").fed_by == "gst"
        assert check("gst").is_configured is True
        assert check("gst").provider.value == "finagg"
        # C2 comes from a second endpoint — filing history is not in the
        # search response.
        assert scan_parameter("C2").fed_by == "gstret"
        assert check("gstret").requires == ("gst",)


# =====================================================================
# SCAN arithmetic
# =====================================================================


class TestScanArithmetic:
    def test_two_yellows_make_one_green(self):
        two_yellow = score_scan({"N1": "Industry", "N4": "State"})
        one_green = score_scan({"N1": "Better than Industry", "N2": None})
        assert two_yellow.pillars[Pillar.N].positives == 1
        assert one_green.pillars[Pillar.N].positives == 1

    def test_an_odd_yellow_is_worth_half_a_green(self):
        """Corrected 5 Oct 2026. This asserted `positives == 0` — a floor —
        and the client's workbook computes `=G+(Y/2)` with no rounding at
        all. DR MED's Stature pillar, one Green and one Yellow, totals 1.5
        there and totalled 1.0 here. The floor marked vendors down for a
        middling answer rather than giving them the half they earned."""
        s = score_scan({"N1": "Industry"})
        assert s.pillars[Pillar.N].Y == 1
        assert s.pillars[Pillar.N].positives == 0.5

    def test_three_yellows_count_as_one_and_a_half(self):
        s = score_scan({"S2": "3-10 Years", "S4": "Wholesaler", "S5": "Rented"})
        assert s.pillars[Pillar.S].positives == 1.5

    def test_na_parameters_leave_both_sides(self):
        """The threshold moves with coverage — that is the design."""
        full = score_scan({"S1": "Listed/Public", "S2": ">10 Years"})
        partial = score_scan({"S1": "Listed/Public", "S2": None})
        assert full.best == 0.4
        assert partial.best == 0.2
        assert full.pct == partial.pct == 100.0

    def test_nothing_scored_is_not_a_pass(self):
        s = score_scan({p.id: None for p in SCAN_PARAMETERS})
        assert s.best == 0
        assert s.passed is False
        assert s.verdict == "Not Scored"

    def test_unrecognised_value_is_treated_as_not_applicable(self):
        s = score_scan({"S1": "Something the catalog has never heard of"})
        assert s.applicable == 0
        assert s.best == 0

    def test_best_achievable_across_all_eighteen(self):
        s = score_scan({p.id: p.options[0][0] for p in SCAN_PARAMETERS})
        assert s.best == BEST_ACHIEVABLE_ALL == 4.30
        assert s.pct == 100.0

    def test_assessment_pillar_flag_tracks_coverage(self):
        assert score_scan(fx.MERIDIAN_SCAN).assessment_evaluated is True
        assert score_scan(fx.KAVERI_SCAN).assessment_evaluated is False

    def test_pillar_weights_are_the_workbook_weights(self):
        s = score_scan({p.id: p.options[0][0] for p in SCAN_PARAMETERS})
        assert s.pillars[Pillar.S].weight == 0.2
        assert s.pillars[Pillar.C].weight == 0.1
        assert s.pillars[Pillar.A].weight == 0.4
        assert s.pillars[Pillar.N].weight == 0.3


# =====================================================================
# Surveillance
# =====================================================================


class TestSurveillance:
    def test_hard_gate_overrides_a_strong_percentage(self):
        """Twelve positives cannot rescue a site that does not exist."""
        values = {**fx.MERIDIAN_SURVEILLANCE, "V1": "No"}
        sv = score_surveillance(values)
        assert sv.gate_failed is True
        assert sv.passed is False
        assert sv.verdict == "Negative"
        assert sv.pct >= 60.0  # the percentage was fine; the gate was not

    def test_not_conducted_is_not_a_failure(self):
        sv = score_surveillance({}, done=False)
        assert sv.done is False
        assert sv.scan_value is None  # A2 stays N/A rather than Negative

    def test_threshold_is_inclusive_at_sixty(self):
        values = {"V1": "Yes", "V2": "High", "V3": "Yes", "V4": "Yes", "V5": "Weak"}
        sv = score_surveillance(values)
        assert sv.pct == 80.0
        assert sv.passed is True

    def test_below_threshold_fails(self):
        values = {"V1": "Yes", "V2": "Low", "V3": "No", "V4": "No", "V5": "Weak"}
        sv = score_surveillance(values)
        assert sv.pct == 20.0
        assert sv.passed is False


# =====================================================================
# Risk ledger
# =====================================================================


class TestRiskLedger:
    def test_baseline_with_no_checks_at_all(self):
        r = score_risk({}, [])
        assert r.score == 50

    def test_unconfigured_rules_report_why(self):
        """A rule with no provider must say so, not score zero silently."""
        r = score_risk(fx.MERIDIAN_CHECKS, fx.MERIDIAN_SELECTED)
        # Sanctions is still a hook — r12 has no provider behind it.
        sanctions = next(l for l in r.ledger if l.id == "r12")
        assert sanctions.state is RuleState.NOT_CONFIGURED
        assert sanctions.explanation == "source not configured"
        assert sanctions.contribution == 0

    def test_gst_rules_are_now_selectable_not_dead(self):
        """r10 (+40) and r11 (-25) moved from 'no provider exists' to
        'this vendor's run did not include the check' — a different fact,
        and the one the coverage section has to report."""
        r = score_risk(fx.MERIDIAN_CHECKS, fx.MERIDIAN_SELECTED)
        for rule_id in ("r10", "r11"):
            line = next(l for l in r.ledger if l.id == rule_id)
            assert line.state is RuleState.NOT_SELECTED
            assert line.contribution == 0

    def test_deselected_check_is_distinct_from_unconfigured(self):
        r = score_risk(fx.KAVERI_CHECKS, fx.KAVERI_SELECTED)
        filings = next(l for l in r.ledger if l.id == "r2")
        assert filings.state is RuleState.NOT_SELECTED
        assert filings.explanation == "check not selected for this vendor"


class TestAStoredResultCountsEvenIfTheBoxIsNotTicked:
    """THE LEDGER WAS READING THE FORM, NOT THE VENDOR. Fixed 2026-12-02.

    Participation was decided by `selected` alone — the boxes currently
    ticked on Step 2. A check that had RUN, returned data and was sitting
    on the findings screen still reported "check not selected for this
    vendor" and contributed nothing, whenever the stored selection no
    longer named it.

    `selected` is an intention and is editable. A stored result is
    evidence, bought and paid for. The two normally agree, and when they
    disagree the evidence is the one to believe.
    """

    @staticmethod
    def _master_only():
        """A master result on file, and an EMPTY selection."""
        return {"master": CheckResult(
            "master", CheckStatus.PASS, value="Active",
            raw_response={"facts": {"status": "Active"}},
        )}

    def test_the_regression(self):
        r = score_risk(self._master_only(), [])
        line = next(l for l in r.ledger if l.id == "r1")
        assert line.state is RuleState.AVAILABLE, (
            "a check with a result on file must not report 'not selected'"
        )

    def test_a_rule_whose_check_never_ran_still_sits_out(self):
        """The fix must not make every rule participate. Nothing ran for
        `whois` here and no box is ticked for it."""
        r = score_risk(self._master_only(), [])
        line = next(l for l in r.ledger if l.id == "r4")
        assert line.state is RuleState.NOT_SELECTED
        assert line.contribution == 0

    def test_a_selected_check_with_no_result_yet_still_participates(self):
        """Unchanged behaviour, pinned. The run may simply not have
        happened yet, and the ledger should not pre-judge it."""
        r = score_risk({}, ["master"])
        line = next(l for l in r.ledger if l.id == "r1")
        assert line.state is RuleState.AVAILABLE

    def test_an_unconfigured_check_is_still_unconfigured(self):
        """A result cannot conjure a provider. r12 is a hook."""
        r = score_risk(self._master_only(), [])
        line = next(l for l in r.ledger if l.id == "r12")
        assert line.state is RuleState.NOT_CONFIGURED

    def test_four_rules_do_not_participate_for_this_vendor(self):
        """Four sit out — but for two different reasons, which the report
        must not merge. r10/r11 were not selected for this run; r12/r13
        have no provider at all. 'We chose not to look' and 'we cannot
        look' are different sentences in the coverage section."""
        r = score_risk(fx.MERIDIAN_CHECKS, fx.MERIDIAN_SELECTED)
        assert r.dead == 4
        assert r.participating == 9
        states = {l.id: l.state for l in r.ledger}
        assert states["r10"] is not states["r12"]

    def test_ledger_is_always_complete(self):
        """Every rule appears, whatever its state. The ledger never shrinks."""
        for checks, selected in (
            ({}, []),
            (fx.AZAHAN_CHECKS, fx.AZAHAN_SELECTED),
            (fx.MERIDIAN_CHECKS, fx.MERIDIAN_SELECTED),
        ):
            assert len(score_risk(checks, selected).ledger) == 13

    def test_score_is_clamped(self):
        assert score_risk({}, []).score == 50
        r = score_risk(fx.MERIDIAN_CHECKS, fx.MERIDIAN_SELECTED)
        assert 0 <= r.score <= 100

    def test_a_malformed_payload_does_not_crash_scoring(self):
        from app.domain.types import CheckResult, CheckStatus

        broken = {"whois": CheckResult("whois", CheckStatus.PASS, value=None)}
        r = score_risk(broken, ["whois"])
        assert next(l for l in r.ledger if l.id == "r4").applied is False


# =====================================================================
# Manual field mapping
# =====================================================================


class TestManualFieldMapping:
    def test_gst_suspended_maps_to_c4_yes(self):
        template = TEMPLATES_BY_ID["m6"]
        assert template.maps_to == "C4"
        assert template.map_when["Suspended"] == "Yes"
        assert template.map_when["Active"] == "No"

    def test_physical_office_is_deliberately_unmapped(self):
        """m1 and m2 ask different questions; only m2 writes S5."""
        assert TEMPLATES_BY_ID["m1"].maps_to is None
        assert TEMPLATES_BY_ID["m2"].maps_to == "S5"

    def test_every_mapping_targets_a_real_parameter_and_option(self):
        valid_ids = {p.id for p in SCAN_PARAMETERS}
        for template in TEMPLATES_BY_ID.values():
            if not template.maps_to:
                continue
            assert template.maps_to in valid_ids
            parameter = next(p for p in SCAN_PARAMETERS if p.id == template.maps_to)
            for target in template.map_when.values():
                assert target in parameter.option_values, (
                    f"{template.id} maps to {target!r}, not an option of "
                    f"{parameter.id}"
                )


class TestPartialRuleAvailability:
    """A rule whose sources are part-unconfigured and part-deselected.

    Counting the two exclusions separately, neither covered all of a rule's
    `needs`, so the rule reported AVAILABLE and contributed zero —
    indistinguishable in the ledger from "we searched and found nothing".
    That is the one thing this ledger exists to prevent.

    THESE TESTS DO NOT READ THE LIVE CATALOG. They used to, through r13
    (news + court), and broke the day `court` was parked as
    NOT_CONFIGURED: r13 became wholly unconfigured and the mixed case
    stopped existing anywhere in the catalog. Rewriting the assertions to
    match would have left two tests that pass while exercising nothing,
    and the defect would sit unguarded until the next time a provider is
    wired up. So the configured/unconfigured states are INJECTED here. The
    scenario is reproduced whether or not any real rule currently has it.
    """

    RULE_ID = "r13"

    @staticmethod
    def _needs(rule_id: str) -> tuple[str, ...]:
        return next(r for r in RISK_RULES if r.id == rule_id).needs

    def _inject(self, monkeypatch, rule_id: str, configured: set[str]) -> None:
        """Force is_configured for this rule's needs; leave every other
        check answering from the real catalog."""
        from app.catalog.checks import check as real_check
        from app.domain import scoring as scoring_mod

        needs = self._needs(rule_id)

        class _Stub:
            def __init__(self, name: str) -> None:
                self.name = name

            @property
            def is_configured(self) -> bool:
                return self.name in configured

        monkeypatch.setattr(
            scoring_mod, "check",
            lambda name: _Stub(name) if name in needs else real_check(name),
        )

    def test_rule_with_no_source_actually_run_is_not_available(self, monkeypatch):
        """One need has no provider, the other exists but was not ticked.

        This is the exact combination that used to report AVAILABLE.
        """
        first, second = self._needs(self.RULE_ID)[:2]
        self._inject(monkeypatch, self.RULE_ID, configured={second})

        r = score_risk({}, ["master"])       # `second` deliberately not selected
        line = next(l for l in r.ledger if l.id == self.RULE_ID)
        assert line.state is RuleState.NOT_SELECTED
        assert line.contribution == 0

    def test_rule_becomes_available_once_one_source_runs(self, monkeypatch):
        second = self._needs(self.RULE_ID)[1]
        self._inject(monkeypatch, self.RULE_ID, configured={second})

        r = score_risk({}, [second])
        line = next(l for l in r.ledger if l.id == self.RULE_ID)
        assert line.state is RuleState.AVAILABLE

    def test_all_sources_unconfigured_is_not_configured(self, monkeypatch):
        """The other half of the same fix: nothing exists, so nothing ran.

        Selecting every need must NOT promote the rule to available — a
        ticked box is not a wired-up provider.
        """
        self._inject(monkeypatch, self.RULE_ID, configured=set())

        r = score_risk({}, list(self._needs(self.RULE_ID)))
        line = next(l for l in r.ledger if l.id == self.RULE_ID)
        assert line.state is RuleState.NOT_CONFIGURED
        assert line.contribution == 0
