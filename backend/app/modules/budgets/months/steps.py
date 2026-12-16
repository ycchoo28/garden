"""The next step after closing a month: check its variance report (ADR 0033).

Pure: a closed month never reopens, so the obvious next step is to review budget against
approved spend for that month. `app.shared.next_steps.offer` filters the rule by permission.
"""

from app.shared.next_steps import StepRule

READ_VARIANCE = StepRule(
    kind="read_variance",
    operation="budgets.variance.read",
    permission="budgets.view",
    label="Check the variance report",
    reason="The month is closed. Review budget against approved spend for that month.",
    critical=False,
)

# Every rule, so a test can check each against the contract.
RULES: tuple[StepRule, ...] = (READ_VARIANCE,)


def month_step_rules() -> list[StepRule]:
    """The obvious next steps for a closed month, before the permission filter."""
    return [READ_VARIANCE]
