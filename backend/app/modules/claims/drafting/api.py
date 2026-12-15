"""HTTP endpoints for drafting claims: create, read, add and void lines, submit and withdraw.

Submit is person-only. It is not an agent tool, and an agent login never holds its permission.
Withdraw is an agent tool that waits for the person's confirmation.
"""

import uuid
from typing import Annotated

from fastapi import APIRouter, Depends, Query
from pydantic import AwareDatetime

from app.core.agent import ConfirmAction, confirm_agent_action
from app.core.users import CurrentPerson, require
from app.modules.claims.drafting.schemas import AddLineIn, CreateClaimIn, VoidLineIn
from app.modules.claims.drafting.service import ClaimsService, get_claims_service
from app.modules.claims.schemas import (
    CLAIM_STEP_LISTS,
    ClaimDetailOut,
    ClaimSummaryOut,
    VersionIn,
)
from app.modules.claims.views import ClaimFilters
from app.shared.operations import op
from app.shared.paging import Page, Paged

router = APIRouter()

WITHDRAW_OPERATION = "claims.claim.withdraw"
CLAIMS = Paged(
    table="claims.claim",
    growth="time",
    sort=("created_at desc", "id desc"),
    index="ix_claim_created_at_id",
)


@router.get(
    "",
    response_model=Page[ClaimSummaryOut],
    **op(
        "claims.claim.list",
        "List the claims the caller may see, newest first: their own, and their department's if "
        "they manage it. Finance and admin see every claim.",
        confirm=False,
        collections={"$.items": CLAIMS},
    ),
)
async def list_claims(
    person: Annotated[CurrentPerson, require("claims.view")],
    service: Annotated[ClaimsService, Depends(get_claims_service)],
    limit: Annotated[int, CLAIMS.limit_param()] = CLAIMS.default_limit,
    offset: Annotated[int, CLAIMS.offset_param()] = 0,
    search: Annotated[
        str | None,
        Query(max_length=200, description="Only claims whose title or claimant name holds this."),
    ] = None,
    created_from: Annotated[
        AwareDatetime | None, Query(description="Only claims created at or after this time.")
    ] = None,
    created_to: Annotated[
        AwareDatetime | None, Query(description="Only claims created before this time.")
    ] = None,
) -> Page[ClaimSummaryOut]:
    filters = ClaimFilters(search=search, created_from=created_from, created_to=created_to)
    claims = await service.list_visible(person, filters, limit=limit + 1, offset=offset)
    return CLAIMS.offset_page(
        [ClaimSummaryOut.of(item) for item in claims],
        limit=limit,
        offset=offset,
        total=await service.count_visible(person, filters),
    )


@router.post(
    "",
    response_model=ClaimDetailOut,
    status_code=201,
    **op(
        "claims.claim.create",
        "Create a draft claim, then add its lines. Only the person can certify and submit it, "
        "in the portal: an agent cannot.",
        confirm=False,
        collections=CLAIM_STEP_LISTS,
    ),
)
async def create_claim(
    body: CreateClaimIn,
    person: Annotated[CurrentPerson, require("claims.create")],
    service: Annotated[ClaimsService, Depends(get_claims_service)],
) -> ClaimDetailOut:
    return ClaimDetailOut.of(await service.create(person, body.title))


@router.get(
    "/{claim_id}",
    response_model=ClaimDetailOut,
    **op(
        "claims.claim.read",
        "Read one claim with its lines, receipts, decision history and the steps offered next. "
        "Amounts are US dollars.",
        confirm=False,
        collections=CLAIM_STEP_LISTS,
    ),
)
async def read_claim(
    claim_id: uuid.UUID,
    person: Annotated[CurrentPerson, require("claims.view")],
    service: Annotated[ClaimsService, Depends(get_claims_service)],
) -> ClaimDetailOut:
    return ClaimDetailOut.of(await service.detail(person, claim_id))


@router.post(
    "/{claim_id}/lines",
    response_model=ClaimDetailOut,
    status_code=201,
    **op(
        "claims.line.add",
        "Add a categorised line to a draft or rejected claim. Attach the receipt file first, "
        "then pass its SHA-256 as receipt_sha256.",
        confirm=False,
        collections=CLAIM_STEP_LISTS,
    ),
)
async def add_line(
    claim_id: uuid.UUID,
    body: AddLineIn,
    person: Annotated[CurrentPerson, require("claims.create")],
    service: Annotated[ClaimsService, Depends(get_claims_service)],
) -> ClaimDetailOut:
    detail = await service.add_line(
        person,
        claim_id,
        expected_version=body.expected_version,
        category=body.category,
        spent_on=body.spent_on,
        amount=body.amount,
        description=body.description,
        receipt_sha256=body.receipt_sha256,
    )
    return ClaimDetailOut.of(detail)


@router.post(
    "/{claim_id}/lines/{line_id}/void",
    response_model=ClaimDetailOut,
    **op(
        "claims.line.void",
        "Void a line on a draft or rejected claim. The line stays in the history.",
        confirm=False,
        collections=CLAIM_STEP_LISTS,
    ),
)
async def void_line(
    claim_id: uuid.UUID,
    line_id: uuid.UUID,
    body: VoidLineIn,
    person: Annotated[CurrentPerson, require("claims.create")],
    service: Annotated[ClaimsService, Depends(get_claims_service)],
) -> ClaimDetailOut:
    detail = await service.void_line(
        person,
        claim_id,
        line_id,
        expected_version=body.expected_version,
        reason=body.reason,
    )
    return ClaimDetailOut.of(detail)


@router.post(
    "/{claim_id}/submit",
    response_model=ClaimDetailOut,
    **op(
        "claims.claim.submit",
        "Certify and submit a claim for approval. Person-only: an agent cannot submit a claim.",
        tool=False,
        confirm=False,
        collections=CLAIM_STEP_LISTS,
    ),
)
async def submit_claim(
    claim_id: uuid.UUID,
    body: VersionIn,
    person: Annotated[CurrentPerson, require("claims.submit")],
    service: Annotated[ClaimsService, Depends(get_claims_service)],
) -> ClaimDetailOut:
    return ClaimDetailOut.of(
        await service.submit(person, claim_id, expected_version=body.expected_version)
    )


@router.post(
    "/{claim_id}/withdraw",
    response_model=ClaimDetailOut,
    **op(
        WITHDRAW_OPERATION,
        "Withdraw a submitted claim before anyone has decided it. The person confirms this first. "
        "A withdrawn claim cannot be changed or submitted again.",
        confirm=True,
        collections=CLAIM_STEP_LISTS,
    ),
)
async def withdraw_claim(
    claim_id: uuid.UUID,
    body: VersionIn,
    person: Annotated[CurrentPerson, require("claims.withdraw")],
    confirm: Annotated[ConfirmAction, confirm_agent_action(WITHDRAW_OPERATION)],
    service: Annotated[ClaimsService, Depends(get_claims_service)],
) -> ClaimDetailOut:
    await confirm()
    return ClaimDetailOut.of(
        await service.withdraw(person, claim_id, expected_version=body.expected_version)
    )
