"""The cockpit's server-side demo (`?mock=1`) follows the service's rule: what only a person may do in the workspace is
refused with the service's status and sentence, and what the cockpit saves is an unreviewed proposal (#574)."""
import pytest
from fastapi import HTTPException

from cairnmind.terminal import person_proof
from cairnmind.ui.event_bus import UiEventBus
from cairnmind.ui.mock_state import MockUiState
from cairnmind.ui.schemas import (
    TASK_OF_A_PLAN_REFUSED,
    CloneVersionRequest,
    CreateFactRequest,
    CreatePlanRequest,
    CreateTaskRequest,
    DecisionActionRequest,
    PromotePlanRequest,
    UpdatePlanRequest,
)


@pytest.fixture
def state():
    return MockUiState(UiEventBus())


def refused(call, sentence=person_proof.PROOF_MISSING):
    with pytest.raises(HTTPException) as caught:
        call()
    assert (caught.value.status_code, caught.value.detail) == (403, sentence)


def unchanged(state, call, sentence=person_proof.PROOF_MISSING):
    plans, tasks, claims, detected = (len(state.plans), len(state.tasks), len(state.claims), len(state.detected_decisions))
    before = [d["status"] for d in state.detected_decisions]
    refused(call, sentence)
    assert (len(state.plans), len(state.tasks), len(state.claims), len(state.detected_decisions)) == (plans, tasks, claims, detected)
    assert [d["status"] for d in state.detected_decisions] == before


@pytest.mark.parametrize("action", ["accept", "ignore"])
def test_a_detected_decision_is_not_accepted_or_ignored(state, action):
    decision = state.detected_decisions[0]["id"]
    unchanged(state, lambda: state.decide_detected_decision(decision, DecisionActionRequest(action=action)))


def test_a_plan_is_not_created(state):
    unchanged(state, lambda: state.create_plan(CreatePlanRequest(title="A plan")))


def test_a_plan_is_not_edited(state):
    plan = state.plans[0]
    unchanged(state, lambda: state.update_plan(plan["id"], UpdatePlanRequest(expected_version=plan["version"], goal="x")))


def test_a_plan_is_not_promoted(state):
    plan = state.plans[0]
    unchanged(state, lambda: state.promote_plan(plan["id"], PromotePlanRequest(expected_version=plan["version"], force=True)))


def test_a_confirmed_task_is_not_stored(state):
    unchanged(state, lambda: state.create_task(CreateTaskRequest(title="t", status="confirmed")))


def test_a_task_with_a_plan_is_not_stored(state):
    plan = state.plans[0]
    unchanged(
        state,
        lambda: state.create_task(CreateTaskRequest(title="t", plan_id=plan["id"], expected_version=plan["version"])),
        TASK_OF_A_PLAN_REFUSED,
    )


def test_a_plan_version_is_not_cloned_as_a_plan(state):
    plan = state.plans[0]
    unchanged(state, lambda: state.clone_version_as_draft("plan", plan["id"], CloneVersionRequest(source_version=plan["version"])))


def test_what_the_cockpit_saves_is_a_degraded_proposal(state):
    fact = state.create_fact(CreateFactRequest(key="k", title="t", content="c"))["claim"]
    task = state.create_task(CreateTaskRequest(title="t"))["task"]
    claim = state.claims[1]
    claim_clone = state.clone_version_as_draft("claim", claim["id"], CloneVersionRequest(source_version=claim["version"]))["draft_claim"]
    task_clone = state.clone_version_as_draft("task", state.tasks[-1]["id"], CloneVersionRequest(source_version=state.tasks[-1]["version"]))["draft_task"]
    # a clone is a standalone proposal with nothing carried over from the source's plan, evidence or gate
    assert state.tasks[-1]["plan_id"] != "standalone-drafts"
    assert task_clone["plan_id"] == "standalone-drafts" and task_clone["claim_ids"] == [] and task_clone["depends_on"] == []
    assert task_clone["evidence_status"] == "UNVERIFIED" and task_clone["evidence_verified"] == 0
    assert task_clone["test_gate"]["status"] == "MISSING"
    assert claim_clone["task_ids"] == [] and claim_clone["drift_kind"] == "MATCH"
    for saved in (fact, task, claim_clone, task_clone):
        assert saved["status"] == "proposed"
        assert saved["origin"]["category"] == "MCP_DEGRADED" and saved["origin"]["origin_evidence"] == "degraded"
    assert fact["provenance_status"] == claim_clone["provenance_status"] == "UNVERIFIED"
