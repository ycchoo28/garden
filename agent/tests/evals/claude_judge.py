"""A judge that runs through Claude Code with the Claude eval login, in the same sandbox."""

from __future__ import annotations

from tests.evals.harnesses.claude import ClaudeHarness
from tests.evals.harnesses.native import failed_turn
from tests.evals.knowledge_grading import JudgeUnavailable


class ClaudeJudge:
    def __init__(self, harness: ClaudeHarness, model: str) -> None:
        self.harness = harness
        self.model = model

    def complete(self, *, system_prompt: str, user_prompt: str) -> str:
        run, _ = self.harness.ask(model=self.model, prompt=user_prompt, system_prompt=system_prompt)
        problem = failed_turn(run)
        if problem is not None:
            raise JudgeUnavailable(
                f"The Claude judge did not answer: {problem.message}", stops_run=problem.stops_run
            )
        return run.final_answer
