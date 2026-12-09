"""Next steps the server offers after an operation, for people and agents alike (ADR 0033).

A module decides from a record's state which steps are obvious and describes each as a `StepRule`.
`offer` then applies the permission filter: a step the caller may take is kept, a step that needs a
person-only permission the person holds is kept for an Agent login and marked `person_only`, and
any other step is left out. A step is advice, not a permit: the operation checks everything again.
"""

from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from typing import Protocol


class StepCaller(Protocol):
    """What `offer` reads from the signed-in person: the users core's `CurrentPerson` fits it."""

    @property
    def permissions(self) -> frozenset[str]: ...

    @property
    def person_only(self) -> frozenset[str]: ...


@dataclass(frozen=True)
class StepRule:
    """One step a module may offer. `label` and `reason` are fixed text: no data goes into them."""

    kind: str
    operation: str
    permission: str
    label: str
    reason: str
    # True exactly when the operation is `confirm=True`. A test checks this against the contract.
    critical: bool
    needs: tuple[str, ...] = ()


@dataclass(frozen=True)
class Step:
    kind: str
    operation: str
    arguments: Mapping[str, str]
    label: str
    reason: str
    critical: bool
    person_only: bool
    needs: tuple[str, ...] = field(default_factory=tuple)


def offer(
    rules: Iterable[StepRule], caller: StepCaller, arguments: Mapping[str, str]
) -> list[Step]:
    """The steps the caller may be offered, in the rules' order, each with the same arguments."""
    steps: list[Step] = []
    for rule in rules:
        if rule.permission in caller.permissions:
            person_only = False
        elif rule.permission in caller.person_only:
            person_only = True
        else:
            continue
        steps.append(
            Step(
                kind=rule.kind,
                operation=rule.operation,
                arguments=dict(arguments),
                label=rule.label,
                reason=rule.reason,
                critical=rule.critical,
                person_only=person_only,
                needs=rule.needs,
            )
        )
    return steps
