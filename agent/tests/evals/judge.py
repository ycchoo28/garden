"""The judge of a model run: its settings, and the rule that it is independent of the tested model.

A judged task is never graded by the model that answered it, unless the developer says so.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

from tests.evals.knowledge_grading import AnswerJudgeGrader, JudgeModel, OpenAICompatibleJudge
from tests.evals.task_types import EvalTask
from tests.shared.transcript import StepFailed

ALLOW_SAME_FAMILY_FLAG = "--allow-same-family-judge"

# Words in a model id that name its family. Anything else is its own family, by its first word.
_FAMILIES = {
    "chatgpt": "gpt",
    "codex": "gpt",
    "gpt": "gpt",
    "claude": "claude",
    "gemini": "gemini",
    "gemma": "gemini",
    "codestral": "mistral",
    "devstral": "mistral",
    "magistral": "mistral",
    "ministral": "mistral",
    "mistral": "mistral",
    "mixtral": "mistral",
    "kimi": "kimi",
    "moonshot": "kimi",
    "deepseek": "deepseek",
    "glm": "glm",
    "grok": "grok",
    "llama": "llama",
    "qwen": "qwen",
}


def model_family(model: str) -> str:
    """The family of a plain or provider-prefixed model id, such as `openrouter/openai/gpt-5`."""
    name = model.strip().lower().rsplit("/", 1)[-1]
    # Cloud catalogues write the provider before a dot, as in `us.anthropic.claude-...`.
    name = re.sub(r"^(?:[a-z]+\.)+", "", name)
    words = re.findall(r"[a-z]+\d*", name)
    if not words:
        return name
    if re.fullmatch(r"o\d", words[0]):
        return "gpt"
    for word in words:
        family = _FAMILIES.get(word.rstrip("0123456789"))
        if family is not None:
            return family
    return words[0]


@dataclass(frozen=True)
class Judge:
    """The judge a model run uses for its judged tasks."""

    model: str
    client: JudgeModel
    # Credentials removed from every record of the run.
    secrets: tuple[str, ...] = ()
    allow_same_family: bool = False


def is_judged(task: EvalTask) -> bool:
    return any(isinstance(grader, AnswerJudgeGrader) for grader in task.graders)


def judge_from_environment(environ: dict[str, str], *, allow_same_family: bool = False) -> Judge:
    url, key, model = (
        environ.get(f"GARDEN_EVAL_JUDGE_{name}", "").strip() for name in ("URL", "KEY", "MODEL")
    )
    missing = [
        f"GARDEN_EVAL_JUDGE_{name}"
        for name, value in (("URL", url), ("KEY", key), ("MODEL", model))
        if not value
    ]
    if missing:
        raise StepFailed(
            "This run has judged tasks and needs a judge. Set "
            f"{', '.join(missing)} (an OpenAI-compatible chat model of another family than the "
            "tested one). See docs/agent-evals.md."
        )
    if model == "default":
        raise StepFailed("GARDEN_EVAL_JUDGE_MODEL must name a model, not `default`.")
    return Judge(
        model=model,
        client=OpenAICompatibleJudge(url, key, model),
        secrets=(key,),
        allow_same_family=allow_same_family,
    )


def check_judge(tasks: list[EvalTask], models: list[str], judge: Judge | None) -> None:
    """Refuse, before the first trial, a run whose judged tasks have no independent judge."""
    if not any(is_judged(task) for task in tasks):
        return
    if judge is None:
        raise StepFailed("This run has judged tasks and needs a judge.")
    if judge.allow_same_family:
        return
    family = model_family(judge.model)
    same = [model for model in models if model_family(model) == family]
    if same:
        raise StepFailed(
            f"The judge {judge.model} is of the same model family ({family}) as the tested "
            f"{', '.join(same)}. Choose another judge, or pass {ALLOW_SAME_FAMILY_FLAG} to accept "
            "it; the trial records will say so."
        )
