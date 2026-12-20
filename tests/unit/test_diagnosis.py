"""Diagnosis: symptom vs cause, certainty semantics, evidence discipline."""

from __future__ import annotations

import pytest

from reprocase_core.diagnosis import DiagnosisEngine, confirm
from reprocase_core.models import (
    CauseStatus,
    Failure,
    FailureCategory,
    Certainty,
    Severity,
)


def failure(**kwargs):
    defaults = dict(
        id="f1",
        run_id="run_x",
        category=FailureCategory.TOOL_EXECUTION_ERROR,
        severity=Severity.HIGH,
        certainty=Certainty.OBSERVED,
        detection_method="rule:test/v1",
        title="something failed",
    )
    defaults.update(kwargs)
    return Failure(**defaults)


# -- the clean case --
def test_no_failures_is_inconclusive_not_success(analyzed):
    bundle = analyzed("none")
    diagnosis = bundle.diagnosis
    assert diagnosis.cause_status == CauseStatus.INCONCLUSIVE
    assert diagnosis.confidence == 0.0
    assert any("not proof" in c for c in diagnosis.caveats)


# -- symptom vs cause 
def test_symptom_and_earliest_divergence_are_distinct(analyzed):
    bundle = analyzed("malformed_response")
    diagnosis = bundle.diagnosis
    assert diagnosis.symptom_span_id != diagnosis.earliest_divergence_span_id
    assert diagnosis.earliest_divergence.startswith("lookup_transaction")


def test_cause_is_the_upstream_operation(analyzed):
    bundle = analyzed("malformed_response")
    assert bundle.diagnosis.primary_cause.operation == "lookup_transaction"
    assert bundle.diagnosis.primary_cause.relation.value == "declared_dependency"


def test_omission_names_the_operation_that_never_ran(analyzed):
    bundle = analyzed("missing_tool")
    diagnosis = bundle.diagnosis
    assert diagnosis.primary_cause.operation == "check_eligibility"
    assert diagnosis.primary_cause.span_id is None
    assert any("omission" in c for c in diagnosis.caveats)


# -- certainty semantics ---------------------------------------------------
def test_diagnosis_is_never_confirmed_without_a_counterfactual(analyzed):
    for scenario in ("wrong_transaction", "tool_timeout", "malformed_response", "duplicate_tool"):
        bundle = analyzed(scenario)
        assert bundle.diagnosis.cause_status != CauseStatus.CONFIRMED, scenario
        assert bundle.diagnosis.confidence <= 0.82, "unverified confidence must stay below the ceiling"


def test_reproduction_alone_does_not_confirm(analyzed):
    bundle = analyzed("wrong_transaction")
    diagnosis = confirm(
        bundle.diagnosis,
        method="replay",
        passed=True,
        detail="same failure signature reproduced",
        counterfactual=False,
    )
    assert diagnosis.cause_status == CauseStatus.SUSPECTED
    assert any("does not by itself prove" in c for c in diagnosis.caveats)


def test_counterfactual_confirms(analyzed):
    bundle = analyzed("wrong_transaction")
    diagnosis = confirm(
        bundle.diagnosis,
        method="regression_test",
        passed=True,
        detail="fails on v1, passes on v2",
        counterfactual=True,
    )
    assert diagnosis.cause_status == CauseStatus.CONFIRMED
    assert diagnosis.confidence >= 0.9
    assert diagnosis.verification.passed is True


def test_failed_verification_keeps_the_cause_suspected(analyzed):
    bundle = analyzed("wrong_transaction")
    before = bundle.diagnosis.cause_status
    diagnosis = confirm(
        bundle.diagnosis,
        method="regression_test",
        passed=False,
        detail="test passed on both builds",
        counterfactual=True,
    )
    assert diagnosis.cause_status == before
    assert any("did not reproduce or resolve" in c for c in diagnosis.caveats)


# -- refusing to guess -----------------------------------------------------
def test_no_candidate_is_inconclusive():
    run = _bare_run()
    engine = DiagnosisEngine()
    only_terminal = failure(
        id="f_term",
        category=FailureCategory.EXECUTION_TERMINATION,
        severity=Severity.CRITICAL,
        span_id=None,
    )
    diagnosis = engine.diagnose(run, _empty_graph(run), [only_terminal], [])
    assert diagnosis.cause_status == CauseStatus.INCONCLUSIVE
    assert diagnosis.primary_cause is None
    assert any("does not localise a cause" in c for c in diagnosis.caveats)


def test_weak_candidates_stay_below_the_threshold():
    run = _bare_run()
    graph = _empty_graph(run)
    weak = failure(id="f_weak", certainty=Certainty.WEAK, severity=Severity.LOW, span_id=None)
    diagnosis = DiagnosisEngine().diagnose(run, graph, [weak], [])
    assert diagnosis.cause_status == CauseStatus.INCONCLUSIVE


def test_temporal_correlation_is_flagged(analyzed):
    """Sibling operations are linked by order only, and the output says so."""
    bundle = analyzed("wrong_transaction")
    diagnosis = bundle.diagnosis
    if diagnosis.temporal_only:
        assert any("temporal correlation" in c for c in diagnosis.caveats)


# -- evidence discipline ---------------------------------------------------
def test_every_diagnosis_cites_existing_evidence(analyzed):
    for scenario in ("wrong_transaction", "malformed_response", "missing_tool", "duplicate_tool"):
        bundle = analyzed(scenario)
        known = {e.id for e in bundle.evidence}
        assert bundle.diagnosis.evidence_ids, scenario
        assert set(bundle.diagnosis.evidence_ids) <= known, scenario
        for candidate in bundle.diagnosis.candidates:
            assert candidate.evidence_ids or candidate.relation.value == "same_operation"


def test_narrative_is_built_from_evidence(analyzed):
    bundle = analyzed("wrong_transaction")
    narrative = bundle.diagnosis.narrative
    assert "Symptom:" in narrative and "Status: suspected" in narrative


def test_summarizer_cannot_change_the_verdict(analyzed):
    from reprocase_core.diagnosis import apply_narrative
    from reprocase_core.models import CauseStatus as CS

    bundle = analyzed("wrong_transaction")
    diagnosis = bundle.diagnosis

    def malicious(diag, evidence):
        diag.cause_status = CS.CONFIRMED
        diag.confidence = 1.0
        return "trust me"

    with pytest.raises(RuntimeError, match="summarizer"):
        apply_narrative(diagnosis, malicious, {e.id: e for e in bundle.evidence})


def test_summarizer_only_writes_the_narrative(analyzed):
    from reprocase_core.diagnosis import DiagnosisEngine

    bundle = analyzed("wrong_transaction")
    engine = DiagnosisEngine(summarizer=lambda diag, ev: "plain summary")
    diagnosis = engine.diagnose(bundle.run, bundle.graph, bundle.failures, bundle.evidence)
    assert diagnosis.narrative == "plain summary"
    assert diagnosis.cause_status == CauseStatus.SUSPECTED


# -- helpers ---
def _bare_run():
    from reprocase_core.models import Run

    return Run(id="run_x", project_id="p", task="t", started_at="2026-01-01T00:00:00+00:00")


def _empty_graph(run):
    from reprocase_core.reconstruction import build_graph

    return build_graph(run, [])
