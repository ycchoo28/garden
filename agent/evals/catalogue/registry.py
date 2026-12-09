"""All registered eval tasks."""

from typing import cast

from evals.task_types import EvalTask
from evals.tasks import TASKS as CLAIM_TASKS
from evals.tasks.knowledge.knowledge_answers import TASKS as KNOWLEDGE_TASKS

TASKS: dict[str, EvalTask] = cast(dict[str, EvalTask], {**CLAIM_TASKS, **KNOWLEDGE_TASKS})
