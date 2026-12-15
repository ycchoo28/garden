"""Next steps of the claims chain (ADR 0033): after each operation, by permission and scope."""

from dataclasses import dataclass, field
from typing import Any, get_args

import pytest
from fastapi import FastAPI
from httpx import AsyncClient

from app.modules.claims.rules import ClaimStatus
from app.modules.claims.schemas import ClaimNextStepOut
from app.modules.claims.steps import RULES, claim_step_rules
from app.modules.claims.tests.test_claims import LENA, MARCUS, PNG, PRIYA
from app.shared.next_steps import offer
from tests.fakes import FakeIdentity
from tests.support import bearer, cli_sign_in, sign_in


def kinds(body: dict[str, Any]) -> list[str]:
    return [step["kind"] for step in body["next_steps"]]


async def upload_receipt(client: AsyncClient) -> str:
    response = await client.post("/api/files", files={"file": ("receipt.png", PNG, "image/png")})
    assert response.status_code == 200, response.text
    return str(response.json()["sha256"])


async def add_line(
    client: AsyncClient, claim_id: str, version: int, receipt_sha256: str, amount: str = "42.50"
) -> dict[str, Any]:
    response = await client.post(
        f"/api/claims/{claim_id}/lines",
        json={
            "expected_version": version,
            "category": "travel",
            "spent_on": "2026-10-02",
            "amount": amount,
            "description": "Train ticket",
            "receipt_sha256": receipt_sha256,
        },
    )
    assert response.status_code == 201, response.text
    return dict(response.json())


@pytest.mark.asyncio
async def test_each_operation_in_the_claims_chain_offers_the_next_step(
    client: AsyncClient, identity: FakeIdentity
) -> None:
    await sign_in(client, identity, MARCUS)
    receipt = await upload_receipt(client)

    created = await client.post("/api/claims", json={"title": "Next steps journey"})
    assert created.status_code == 201, created.text
    claim_id = created.json()["claim"]["id"]
    assert created.json()["next_steps"] == [
        {
            "kind": "add_line",
            "operation": "claims.line.add",
            "arguments": {"claim_id": claim_id},
            "label": "Add a line",
            "reason": "The claim has no lines yet. Attach a receipt and add a line.",
            "critical": False,
            "person_only": False,
            "needs": ["file"],
        }
    ]

    with_line = await add_line(client, claim_id, created.json()["claim"]["version"], receipt)
    assert with_line["next_steps"] == [
        {
            "kind": "submit",
            "operation": "claims.claim.submit",
            "arguments": {"claim_id": claim_id},
            "label": "Submit the claim",
            "reason": "The claim has lines. Certify and submit it for approval.",
            "critical": False,
            "person_only": False,
            "needs": [],
        }
    ]

    # Voiding the only line drops back to add_line.
    line_id = with_line["lines"][0]["id"]
    voided = await client.post(
        f"/api/claims/{claim_id}/lines/{line_id}/void",
        json={"expected_version": with_line["claim"]["version"], "reason": "Wrong receipt"},
    )
    assert voided.status_code == 200, voided.text
    assert kinds(voided.json()) == ["add_line"]

    # Add a line again and submit: the claimant sees no next step while waiting for approval.
    with_line = await add_line(client, claim_id, voided.json()["claim"]["version"], receipt)
    submitted = await client.post(
        f"/api/claims/{claim_id}/submit",
        json={"expected_version": with_line["claim"]["version"]},
    )
    assert submitted.status_code == 200, submitted.text
    assert submitted.json()["next_steps"] == []

    # The manager who may decide sees `decide`.
    await sign_in(client, identity, PRIYA)
    as_manager = await client.get(f"/api/claims/{claim_id}")
    assert as_manager.status_code == 200, as_manager.text
    assert as_manager.json()["next_steps"] == [
        {
            "kind": "decide",
            "operation": "claims.claim.decide",
            "arguments": {"claim_id": claim_id},
            "label": "Decide the claim",
            "reason": "The claim is waiting for approval, and you may decide it.",
            "critical": False,
            "person_only": False,
            "needs": [],
        }
    ]

    # Finance cannot decide the manager step yet, so sees no step.
    await sign_in(client, identity, LENA)
    as_finance = await client.get(f"/api/claims/{claim_id}")
    assert as_finance.status_code == 200, as_finance.text
    assert as_finance.json()["next_steps"] == []

    # Manager approves -> claim is approved -> no next step.
    await sign_in(client, identity, PRIYA)
    decided = await client.post(
        f"/api/claims/{claim_id}/decision",
        json={"expected_version": as_manager.json()["claim"]["version"], "decision": "approve"},
    )
    assert decided.status_code == 200, decided.text
    assert decided.json()["next_steps"] == []


@pytest.mark.asyncio
async def test_rejected_and_withdrawn_claims_next_steps(
    client: AsyncClient, identity: FakeIdentity
) -> None:
    await sign_in(client, identity, MARCUS)
    receipt = await upload_receipt(client)
    created = (await client.post("/api/claims", json={"title": "Reject then resubmit"})).json()
    claim_id = created["claim"]["id"]
    with_line = await add_line(client, claim_id, created["claim"]["version"], receipt)
    submitted = (
        await client.post(
            f"/api/claims/{claim_id}/submit",
            json={"expected_version": with_line["claim"]["version"]},
        )
    ).json()

    await sign_in(client, identity, PRIYA)
    rejected = await client.post(
        f"/api/claims/{claim_id}/decision",
        json={
            "expected_version": submitted["claim"]["version"],
            "decision": "reject",
            "reason": "Clarify trip",
        },
    )
    assert rejected.status_code == 200, rejected.text
    # The manager cannot edit or submit Marcus's claim.
    assert rejected.json()["next_steps"] == []

    # Marcus sees `submit` (claim is rejected with lines, ready to correct or resubmit).
    await sign_in(client, identity, MARCUS)
    as_claimant = (await client.get(f"/api/claims/{claim_id}")).json()
    assert kinds(as_claimant) == ["submit"]

    # Resubmit then withdraw -> withdrawn claim has no next steps.
    resubmitted = (
        await client.post(
            f"/api/claims/{claim_id}/submit",
            json={"expected_version": as_claimant["claim"]["version"]},
        )
    ).json()
    withdrawn = await client.post(
        f"/api/claims/{claim_id}/withdraw",
        json={"expected_version": resubmitted["claim"]["version"]},
    )
    assert withdrawn.status_code == 200, withdrawn.text
    assert withdrawn.json()["next_steps"] == []


@pytest.mark.asyncio
async def test_agent_login_marks_person_only_steps(
    client: AsyncClient, identity: FakeIdentity
) -> None:
    await sign_in(client, identity, MARCUS)
    receipt = await upload_receipt(client)
    created = (await client.post("/api/claims", json={"title": "Agent steps"})).json()
    claim_id = created["claim"]["id"]

    marcus_token = await cli_sign_in(client, identity, MARCUS)
    as_agent_draft = (
        await client.get(f"/api/claims/{claim_id}", headers=bearer(marcus_token))
    ).json()
    assert as_agent_draft["next_steps"][0]["kind"] == "add_line"
    assert as_agent_draft["next_steps"][0]["person_only"] is False

    # Add a line -> agent sees `submit` marked person_only=True.
    with_line = await add_line(client, claim_id, created["claim"]["version"], receipt)
    as_agent_ready = (
        await client.get(f"/api/claims/{claim_id}", headers=bearer(marcus_token))
    ).json()
    assert as_agent_ready["next_steps"][0]["kind"] == "submit"
    assert as_agent_ready["next_steps"][0]["person_only"] is True

    # Submit as person, then Priya's agent reads -> sees `decide` marked person_only=True.
    await sign_in(client, identity, MARCUS)
    submitted = await client.post(
        f"/api/claims/{claim_id}/submit",
        json={"expected_version": with_line["claim"]["version"]},
    )
    assert submitted.status_code == 200, submitted.text

    priya_token = await cli_sign_in(client, identity, PRIYA)
    as_priya_agent = (
        await client.get(f"/api/claims/{claim_id}", headers=bearer(priya_token))
    ).json()
    assert as_priya_agent["next_steps"][0]["kind"] == "decide"
    assert as_priya_agent["next_steps"][0]["person_only"] is True


@dataclass(frozen=True)
class StubCaller:
    permissions: frozenset[str] = field(default_factory=frozenset[str])
    person_only: frozenset[str] = field(default_factory=frozenset[str])


def test_step_rules_match_schema_and_contract(app: FastAPI) -> None:
    schema_kinds = set(get_args(ClaimNextStepOut.model_fields["kind"].annotation))
    assert {rule.kind for rule in RULES} == schema_kinds

    operations: dict[str, dict[str, Any]] = {}
    for path_item in app.openapi()["paths"].values():
        for operation in path_item.values():
            if isinstance(operation, dict) and "operationId" in operation:
                operations[operation["operationId"]] = operation

    for rule in RULES:
        assert rule.operation in operations, f"unknown operation {rule.operation}"
        assert rule.critical is bool(operations[rule.operation]["x-agent"]["confirm"])

    # Permission filter drops steps the caller lacks.
    rules = claim_step_rules(ClaimStatus.DRAFT, is_claimant=True, has_lines=False, may_decide=False)
    assert offer(rules, StubCaller(), {"claim_id": "1"}) == []
