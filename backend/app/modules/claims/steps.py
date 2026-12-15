"""The next steps of the claim chain: add a line, submit, decide (ADR 0033).

Pure: the service supplies the facts it read, and `app.shared.next_steps.offer` filters the rules
by permission. Submitting and deciding are person-only, so an Agent login sees them marked
`person_only` and hands them back to the person.
"""

from app.modules.claims.rules import EDITABLE, ClaimStatus
from app.shared.next_steps import StepRule

ADD_LINE = StepRule(
    kind="add_line",
    operation="claims.line.add",
    permission="claims.create",
    label="Add a line",
    reason="The claim has no lines yet. Attach a receipt and add a line.",
    critical=False,
    needs=("file",),
)
SUBMIT = StepRule(
    kind="submit",
    operation="claims.claim.submit",
    permission="claims.submit",
    label="Submit the claim",
    reason="The claim has lines. Certify and submit it for approval.",
    critical=False,
)
DECIDE = StepRule(
    kind="decide",
    operation="claims.claim.decide",
    permission="claims.decide",
    label="Decide the claim",
    reason="The claim is waiting for approval, and you may decide it.",
    critical=False,
)

# Every rule, so a test can check each against the contract.
RULES: tuple[StepRule, ...] = (ADD_LINE, SUBMIT, DECIDE)


def claim_step_rules(
    status: ClaimStatus, *, is_claimant: bool, has_lines: bool, may_decide: bool
) -> list[StepRule]:
    """The obvious next steps for a claim in this state, before the permission filter."""
    if is_claimant and status in EDITABLE:
        return [SUBMIT] if has_lines else [ADD_LINE]
    if status is ClaimStatus.SUBMITTED and may_decide:
        return [DECIDE]
    return []
