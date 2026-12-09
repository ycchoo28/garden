"""The next steps of the import batch chain: upload, prepare, ask for approval, approve (ADR 0033).

Pure: the service supplies the facts it read, and `app.shared.next_steps.offer` filters the rules
by permission. Preparing runs in the background, and a batch waiting for approval offers its
approval only to a person who may decide it, so the person who asked sees no step there.
"""

from app.modules.knowledge.batches.lifecycle import BatchState
from app.shared.next_steps import StepRule

UPLOAD_FILE = StepRule(
    kind="upload_file",
    operation="knowledge.batch.upload",
    permission="knowledge.batch.prepare",
    label="Add a file",
    reason="The batch has no files yet. Add a Markdown, text or PDF file.",
    critical=False,
    needs=("file",),
)
PREPARE = StepRule(
    kind="prepare",
    operation="knowledge.batch.prepare",
    permission="knowledge.batch.prepare",
    label="Prepare the batch",
    reason="The batch has files. Preparing parses, chunks and embeds them in the background.",
    critical=False,
)
SUBMIT = StepRule(
    kind="submit",
    operation="knowledge.batch.submit",
    permission="knowledge.batch.submit",
    label="Ask for approval",
    reason="The batch is prepared. Another person approves it before it goes live.",
    critical=False,
)
APPROVE = StepRule(
    kind="approve",
    operation="knowledge.batch.approve",
    permission="knowledge.batch.decide",
    label="Decide the batch",
    reason="The batch is waiting for approval, and you may decide it.",
    critical=False,
)

# Every rule, so a test can check each against the contract.
RULES: tuple[StepRule, ...] = (UPLOAD_FILE, PREPARE, SUBMIT, APPROVE)


def batch_step_rules(state: str, *, has_files: bool, may_decide: bool) -> list[StepRule]:
    """The obvious next steps for a batch in this state, before the permission filter."""
    if state == BatchState.UPLOADED:
        return [PREPARE] if has_files else [UPLOAD_FILE]
    if state == BatchState.PREPARED:
        return [SUBMIT]
    if state == BatchState.AWAITING_APPROVAL and may_decide:
        return [APPROVE]
    return []
