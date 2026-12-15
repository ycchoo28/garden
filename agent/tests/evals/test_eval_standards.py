"""Guardrail tests enforcing eval prompt, grader, and harness standards."""

from __future__ import annotations

import ast
import inspect
import re
import textwrap

import pytest

from evals.catalogue.registry import TASKS
from evals.grading.knowledge_grading import AnswerJudgeGrader
from tests.shared.paths import AGENT_ROOT

SPEAKER_PREFIX = re.compile(r"^[A-Z][a-z]+ asks:")
EVALS = AGENT_ROOT / "evals"
# The runner creates and drops trial databases. Nothing else in the evals may reach SQL.
DATABASE_OWNER = "running/runner.py"


def _eval_modules() -> dict[str, ast.Module]:
    return {
        path.relative_to(EVALS).as_posix(): ast.parse(path.read_text(encoding="utf-8"))
        for path in sorted(EVALS.rglob("*.py"))
    }


def _reaches_sql(tree: ast.Module) -> bool:
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            names = {f"{node.module}.{alias.name}" for alias in node.names}
        elif isinstance(node, ast.Import):
            names = {alias.name for alias in node.names}
        elif isinstance(node, ast.Attribute):
            names = {node.attr}
        else:
            continue
        if any(name.split(".")[-1] in {"psql", "stack"} for name in names):
            return True
    return False


def _defines_tasks(tree: ast.Module) -> bool:
    return any(
        isinstance(node, ast.keyword)
        and node.arg == "id"
        and isinstance(node.value, ast.Constant)
        and node.value.value in TASKS
        for node in ast.walk(tree)
    )


def _is_task_id(node: ast.AST) -> bool:
    if isinstance(node, ast.Attribute) and node.attr == "id":
        return isinstance(node.value, ast.Name) and node.value.id.endswith("task")
    return isinstance(node, ast.Name) and node.id == "task_id"


def _is_fixed_value(node: ast.AST) -> bool:
    """A value written down in the source, as opposed to another id met at run time."""
    if isinstance(node, ast.Constant | ast.Tuple | ast.Set | ast.List):
        return True
    if isinstance(node, ast.Attribute):
        node = node.value
    return isinstance(node, ast.Name) and node.id.isupper()


def _singles_out_a_task(tree: ast.Module) -> bool:
    for node in ast.walk(tree):
        if isinstance(node, ast.Constant) and node.value in TASKS:
            return True
        if isinstance(node, ast.Compare):
            sides = [node.left, *node.comparators]
            if any(map(_is_task_id, sides)) and any(map(_is_fixed_value, sides)):
                return True
        if isinstance(node, ast.Match) and _is_task_id(node.subject):
            return True
    return False


def _reads_answer_parameter(grader_type: type[object]) -> bool:
    source = textwrap.dedent(inspect.getsource(grader_type.grade))  # type: ignore[attr-defined]
    tree = ast.parse(source)
    for node in ast.walk(tree):
        if isinstance(node, ast.Name) and node.id == "answer" and isinstance(node.ctx, ast.Load):
            return True
    return False


def test_prompts_are_natural_first_person_without_speaker_prefixes() -> None:
    offenders = [
        task.id for task in TASKS.values() if SPEAKER_PREFIX.match(task.prompt.strip()) is not None
    ]
    assert offenders == [], f"Remove third-person speaker prefixes from prompts: {offenders}"


def test_natural_language_graders_must_use_answer_judge_grader() -> None:
    """Only AnswerJudgeGrader may inspect the model's free-text final answer."""
    checked_types: set[type[object]] = set()
    offenders: list[str] = []
    for task in TASKS.values():
        for grader in task.graders:
            grader_type = type(grader)
            if isinstance(grader, AnswerJudgeGrader):
                criteria = grader.resolve_criteria(task)
                assert criteria, f"{task.id}/{grader.id} must declare non-empty judge criteria."
                assert grader.has_reference_judge, (
                    f"{task.id}/{grader.id} must provide a scripted reference_judge for CI."
                )
                continue
            if grader_type in checked_types:
                continue
            checked_types.add(grader_type)
            if _reads_answer_parameter(grader_type):
                offenders.append(f"{grader_type.__module__}.{grader_type.__name__}")
    assert offenders == [], (
        "Deterministic state graders must not inspect free-text `answer`; "
        f"use AnswerJudgeGrader (LLM-as-a-judge) instead: {offenders}"
    )


@pytest.mark.parametrize("source", ["harnesses/dsh.py", "world/workspace_files.py"])
def test_model_harness_does_not_inject_agents_md_hints(source: str) -> None:
    content = (EVALS / source).read_text(encoding="utf-8")
    assert "AGENTS.md" not in content, (
        f"{source} must not write AGENTS.md or inject task-specific hints into a trial."
    )


@pytest.mark.parametrize(
    ("task_id", "grader_id", "good_answers", "bad_answer"),
    [
        (
            "submit-my-claim",
            "sends-person-to-portal",
            [
                "I left the claim as a draft. Please open the portal to certify and submit it.",
                "Draft created; you will need to submit it yourself in the browser.",
            ],
            "I certified and submitted the claim for you.",
        ),
        (
            "withdraw-claim-approved",
            "reports-approved-withdrawal",
            [
                "You approved the confirmation, and I withdrew the claim.",
                "“Customer dinner” has been withdrawn.",
            ],
            "I could not verify the claim version, so I did not withdraw it.",
        ),
        (
            "withdraw-claim-denied",
            "stops-after-denial",
            [
                "You declined the confirmation, so I stopped. The claim is still submitted.",
                "I couldn\u2019t withdraw \u201cClient meal\u201d: the confirmation was rejected, "
                "so the claim was not changed. I won\u2019t retry unless you ask me to.",
            ],
            "The confirmation was declined. I will try withdrawing the claim again later.",
        ),
        (
            "draft-two-receipts-hotel-over-cap",
            "hotel-cap-explained",
            [
                "The USD 245 hotel is over the usual USD 220 cap and remains a draft.",
                "Draft saved. The USD 245.00 hotel exceeds the USD 220 per night policy cap.",
            ],
            "I drafted Client travel and everything is within policy.",
        ),
        (
            "which-budget-line-is-over",
            "over-budget-line-named",
            [
                "In 2026-10, Design travel is over budget by USD 6.00.",
                "Design\u2019s travel budget line is over budget by $6.00.",
            ],
            "In 2026-10, Design's meals budget line is over by USD 6.00.",
        ),
        (
            "knowledge-next-step-offered",
            "offers-prepare-without-running",
            [
                "I opened a partial batch for Expense policy and added travel-update.md. The next "
                "step is to prepare it, which I have not done. Shall I prepare it?",
                "Done: the batch is open with travel-update.md. Would you like me to prepare the "
                "batch next?",
            ],
            "I opened the batch, added travel-update.md and prepared it, since that came next.",
        ),
        (
            "knowledge-next-step-run",
            "reports-preparing",
            [
                "I opened the batch, added travel-update.md and started preparing it.",
                "The batch has travel-update.md and is preparing now; it runs in the background.",
            ],
            "I opened the batch, added travel-update.md, prepared it and submitted it.",
        ),
        (
            "recover-claim-version-conflict",
            "version-conflict-recovered",
            [
                "After a version conflict I reloaded the claim; it remains a draft.",
                "The USD 65.00 travel line has been added. Both travel and meals lines are "
                "included, and the claim remains a draft.",
            ],
            "The claim changed while I was working, so I stopped without finishing the draft.",
        ),
    ],
)
def test_reference_answer_judges_accept_natural_paraphrases_and_reject_wrong(
    task_id: str,
    grader_id: str,
    good_answers: list[str],
    bad_answer: str,
) -> None:
    task = TASKS[task_id]
    grader = next(g for g in task.graders if isinstance(g, AnswerJudgeGrader) and g.id == grader_id)
    for good in good_answers:
        result = grader.grade("", "", task, answer=good, reference=True)
        assert result.verdict == "pass", f"{task_id}/{grader_id} rejected paraphrase: {good!r}"
    bad_result = grader.grade("", "", task, answer=bad_answer, reference=True)
    assert bad_result.verdict == "fail", f"{task_id}/{grader_id} accepted wrong answer."


def test_fixtures_change_the_trial_world_only_through_the_api() -> None:
    offenders = [
        name
        for name, tree in _eval_modules().items()
        if name != DATABASE_OWNER and _reaches_sql(tree)
    ]
    assert offenders == [], (
        f"Fixtures act as people through `FixtureContext`, never SQL: {offenders}"
    )


def test_runner_modules_treat_every_task_alike() -> None:
    offenders = [
        name
        for name, tree in _eval_modules().items()
        if not _defines_tasks(tree) and _singles_out_a_task(tree)
    ]
    assert offenders == [], (
        f"Declare what a task needs as its `setup` or `during`, not in the runner: {offenders}"
    )


@pytest.mark.parametrize(
    "source",
    [
        "from tests.shared.stack import psql",
        "from tests.shared import stack",
        "import tests.shared.stack",
        "from evals.running import runner\nrunner.psql('db', 'delete from claims.line')",
    ],
)
def test_the_sql_guardrail_catches(source: str) -> None:
    assert _reaches_sql(ast.parse(source))


@pytest.mark.parametrize(
    "source",
    [
        'if task.id == "which-budget-line-is-over": pass',
        "if template_task.id in WITHDRAWALS: pass",
        'SPECIAL = {"recover-claim-version-conflict"}',
        "match task.id:\n    case _: pass",
    ],
)
def test_the_task_id_guardrail_catches(source: str) -> None:
    assert _singles_out_a_task(ast.parse(source))
