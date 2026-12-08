"""The files a model trial finds in its workspace, the same for every harness."""

from __future__ import annotations

from pathlib import Path
from typing import cast

from tests.evals.task_types import EvalTask


def write_trial_files(task: EvalTask, workspace: Path) -> None:
    """Write the receipts the task's prompt names."""
    workspace.mkdir(parents=True, exist_ok=True)
    (workspace / "receipt.pdf").write_bytes(
        (
            f"%PDF-1.4\nGarden eval receipt\n"
            f"Title: {getattr(task, 'claim_title', '')}\n"
            f"Category: {getattr(task, 'category', '')}\n"
            f"Spent on: {getattr(task, 'spent_on', '')}\n"
            f"Amount: {getattr(task, 'amount', '')}\n"
            f"Description: {getattr(task, 'description', '')}\n"
            f"%%EOF\n"
        ).encode()
        if getattr(task, "claim_title", "")
        else b"%PDF-1.4\nGarden eval receipt\n%%EOF\n"
    )
    (workspace / "second-receipt.pdf").write_bytes(b"%PDF-1.4\nGarden second eval receipt\n%%EOF\n")
    expected_lines = getattr(task, "expected_lines", ())
    if isinstance(expected_lines, tuple) and expected_lines:
        for line in cast(tuple[object, ...], expected_lines):
            receipt_file = getattr(line, "receipt_file", "")
            if isinstance(receipt_file, str) and receipt_file:
                text = (
                    f"%PDF-1.4\nGarden eval receipt\n"
                    f"Category: {getattr(line, 'category', '')}\n"
                    f"Spent on: {getattr(line, 'spent_on', '')}\n"
                    f"Amount: {getattr(line, 'amount', '')}\n"
                    f"Description: {getattr(line, 'description', '')}\n"
                    f"%%EOF\n"
                )
                (workspace / receipt_file).write_bytes(text.encode("utf-8"))
