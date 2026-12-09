"""Next steps of the import batch chain (ADR 0033): after each operation, by permission and scope.

The background job runs in the test through `run_prepare_job` with the fake embedder, as in
`test_api.py`.
"""

import uuid
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from typing import Any, get_args

import pytest
import pytest_asyncio
from fastapi import FastAPI
from httpx import AsyncClient

from app.modules.knowledge.batches.jobs import get_batch_queue, run_prepare_job
from app.modules.knowledge.batches.steps import RULES, batch_step_rules
from app.modules.knowledge.reading.embedding import get_embedder
from app.modules.knowledge.schemas import BatchNextStepOut
from app.modules.knowledge.tests.test_api import (
    DEV_ADMIN,
    LENA,
    RecordingQueue,
    create_collection,
    open_batch,
    upload,
)
from app.shared.next_steps import offer
from tests.fakes import FakeEmbedder, FakeIdentity
from tests.support import bearer, cli_sign_in, sign_in

EVERYONE: dict[str, object] = {"role": "employee", "all_departments": True}
POLICY = b"# Retention\n\nRetention policy keeps records for seven years."


@pytest_asyncio.fixture
async def queue(app: FastAPI) -> AsyncIterator[RecordingQueue]:
    recorder = RecordingQueue()
    app.dependency_overrides[get_batch_queue] = lambda: recorder
    app.dependency_overrides[get_embedder] = lambda: FakeEmbedder()
    yield recorder
    _ = app.dependency_overrides.pop(get_batch_queue)
    _ = app.dependency_overrides.pop(get_embedder)


def kinds(body: dict[str, Any]) -> list[str]:
    return [step["kind"] for step in body["next_steps"]]


async def read(client: AsyncClient, batch_id: str, token: str | None = None) -> dict[str, Any]:
    response = await client.get(
        f"/api/knowledge/batches/{batch_id}", headers=bearer(token) if token else None
    )
    assert response.status_code == 200, response.text
    return dict(response.json())


async def start_preparing(client: AsyncClient, batch_id: str) -> dict[str, Any]:
    """Start preparation as a person does, then run the background job as the worker would."""
    response = await client.post(f"/api/knowledge/batches/{batch_id}/prepare")
    assert response.status_code == 200, response.text
    await run_prepare_job(uuid.UUID(batch_id), embedder=FakeEmbedder())
    return dict(response.json())


async def submitted_batch(client: AsyncClient, identity: FakeIdentity, starter: str) -> str:
    """A batch in a new collection, prepared and sent for approval by `starter`."""
    await sign_in(client, identity, DEV_ADMIN)
    collection_id = await create_collection(client, f"Steps {uuid.uuid4().hex[:8]}", [EVERYONE])
    await sign_in(client, identity, starter)
    batch_id = await open_batch(client, collection_id)
    await upload(client, batch_id, "retention.md", POLICY)
    _ = await start_preparing(client, batch_id)
    response = await client.post(f"/api/knowledge/batches/{batch_id}/submit")
    assert response.status_code == 200, response.text
    return batch_id


@pytest.mark.asyncio
@pytest.mark.usefixtures("queue")
async def test_each_operation_in_the_chain_offers_the_next_step(
    client: AsyncClient, identity: FakeIdentity
) -> None:
    await sign_in(client, identity, DEV_ADMIN)
    collection_id = await create_collection(client, "Chain", [EVERYONE])

    await sign_in(client, identity, LENA)
    created = await client.post(
        f"/api/knowledge/collections/{collection_id}/batches", json={"mode": "full_set"}
    )
    assert created.status_code == 201, created.text
    batch_id = created.json()["id"]
    assert created.json()["next_steps"] == [
        {
            "kind": "upload_file",
            "operation": "knowledge.batch.upload",
            "arguments": {"batch_id": batch_id},
            "label": "Add a file",
            "reason": "The batch has no files yet. Add a Markdown, text or PDF file.",
            "critical": False,
            "person_only": False,
            "needs": ["file"],
        }
    ]

    await upload(client, batch_id, "retention.md", POLICY)
    assert kinds(await read(client, batch_id)) == ["prepare"]

    # Preparing runs in the background, so nothing is obvious until it ends.
    started = await start_preparing(client, batch_id)
    assert started["state"] == "preparing"
    assert started["next_steps"] == []
    prepared = await read(client, batch_id)
    assert prepared["state"] == "prepared"
    assert kinds(prepared) == ["submit"]
    assert prepared["next_steps"][0]["operation"] == "knowledge.batch.submit"

    submitted = await client.post(f"/api/knowledge/batches/{batch_id}/submit")
    assert submitted.status_code == 200, submitted.text
    # Finance asked, and finance does not decide: an empty list, though the work is not done.
    assert submitted.json()["state"] == "awaiting_approval"
    assert submitted.json()["next_steps"] == []

    await sign_in(client, identity, DEV_ADMIN)
    [decide] = (await read(client, batch_id))["next_steps"]
    assert decide["kind"] == "approve"
    assert decide["operation"] == "knowledge.batch.approve"
    assert decide["arguments"] == {"batch_id": batch_id}
    assert decide["person_only"] is False
    assert decide["needs"] == []

    approved = await client.post(f"/api/knowledge/batches/{batch_id}/approve", json={})
    assert approved.status_code == 200, approved.text
    assert approved.json()["state"] == "applied"
    assert approved.json()["next_steps"] == []


@pytest.mark.asyncio
@pytest.mark.usefixtures("queue")
async def test_the_person_who_asked_is_not_offered_the_approval(
    client: AsyncClient, identity: FakeIdentity
) -> None:
    # An admin holds the decision, but nobody decides their own request.
    batch_id = await submitted_batch(client, identity, DEV_ADMIN)
    assert (await read(client, batch_id))["next_steps"] == []


@pytest.mark.asyncio
@pytest.mark.usefixtures("queue")
async def test_an_agent_login_sees_the_approval_as_person_only(
    client: AsyncClient, identity: FakeIdentity
) -> None:
    batch_id = await submitted_batch(client, identity, LENA)

    # The admin's Agent login cannot hold the decision, so the step is handed back to the person.
    admin_agent = await cli_sign_in(client, identity, DEV_ADMIN)
    [decide] = (await read(client, batch_id, admin_agent))["next_steps"]
    assert decide["kind"] == "approve"
    assert decide["person_only"] is True

    # Finance's Agent login: finance does not hold the decision at all, so no step is kept.
    finance_agent = await cli_sign_in(client, identity, LENA)
    assert (await read(client, batch_id, finance_agent))["next_steps"] == []


@pytest.mark.asyncio
@pytest.mark.usefixtures("queue")
async def test_an_agent_login_may_take_the_steps_an_agent_holds(
    client: AsyncClient, identity: FakeIdentity
) -> None:
    await sign_in(client, identity, DEV_ADMIN)
    collection_id = await create_collection(client, "Agent", [EVERYONE])
    token = await cli_sign_in(client, identity, LENA)
    created = await client.post(
        f"/api/knowledge/collections/{collection_id}/batches",
        json={"mode": "full_set"},
        headers=bearer(token),
    )
    assert created.status_code == 201, created.text
    [step] = created.json()["next_steps"]
    assert (step["kind"], step["person_only"], step["needs"]) == ("upload_file", False, ["file"])


def test_each_step_matches_its_operation_in_the_contract(app: FastAPI) -> None:
    operations = {
        operation["operationId"]: operation
        for path in app.openapi()["paths"].values()
        for operation in path.values()
    }
    declared_kinds = set(get_args(BatchNextStepOut.model_fields["kind"].annotation))
    assert {rule.kind for rule in RULES} == declared_kinds
    for rule in RULES:
        assert rule.operation in operations, rule.operation
        assert rule.critical == operations[rule.operation]["x-agent"]["confirm"], rule.kind


@dataclass(frozen=True)
class Caller:
    permissions: frozenset[str]
    person_only: frozenset[str] = field(default_factory=frozenset[str])


def test_rules_follow_the_state_and_the_filter_follows_permissions() -> None:
    assert [
        rule.kind for rule in batch_step_rules("uploaded", has_files=False, may_decide=False)
    ] == ["upload_file"]
    assert [
        rule.kind for rule in batch_step_rules("uploaded", has_files=True, may_decide=False)
    ] == ["prepare"]
    assert batch_step_rules("awaiting_approval", has_files=True, may_decide=False) == []
    for state in ("preparing", "applied", "rejected", "cancelled", "failed", "undone"):
        assert batch_step_rules(state, has_files=True, may_decide=True) == []

    rules = batch_step_rules("prepared", has_files=True, may_decide=False)
    assert offer(rules, Caller(frozenset()), {}) == []
    [kept] = offer(rules, Caller(frozenset({"knowledge.batch.submit"})), {"batch_id": "b"})
    assert (kept.kind, kept.person_only, dict(kept.arguments)) == (
        "submit",
        False,
        {"batch_id": "b"},
    )
    [handed_back] = offer(
        batch_step_rules("awaiting_approval", has_files=True, may_decide=True),
        Caller(frozenset(), person_only=frozenset({"knowledge.batch.decide"})),
        {},
    )
    assert handed_back.person_only is True
