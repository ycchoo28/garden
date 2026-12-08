"""Reading trial records and cells, including those written before there were several harnesses."""

from __future__ import annotations


def harness_of(record: dict[str, object]) -> str:
    """The harness that ran a trial. Records from before ADR 0034 do not say, and were dsh."""
    harness = record.get("harness")
    return harness if isinstance(harness, str) and harness else "dsh"


def upgrade_record(record: dict[str, object]) -> dict[str, object]:
    """A trial record with today's field names, whenever it was written."""
    upgraded = dict(record)
    if "dsh_exit_code" in upgraded:
        upgraded.setdefault("harness_exit_code", upgraded.pop("dsh_exit_code"))
    upgraded["harness"] = harness_of(upgraded)
    return upgraded
