"""The next-step tasks: their batch grader and their reference solutions, without a portal."""

from __future__ import annotations

from pathlib import Path

import pytest

from evals.grading import knowledge_grading
from evals.grading.knowledge_grading import KnowledgeBatchGrader
from evals.tasks.knowledge.task_next_steps import NEXT_STEP_OFFERED, NEXT_STEP_RUN

COLLECTION_ID = "c1"
BATCH_ID = "b2"


def _portal(state: str, files: list[str]) -> dict[str, object]:
    return {
        "/api/knowledge/collections": [{"id": COLLECTION_ID, "name": "Expense policy"}],
        f"/api/knowledge/batches?collection_id={COLLECTION_ID}": [
            {"id": BATCH_ID, "state": state},
            {"id": "b1", "state": "applied"},
        ],
        f"/api/knowledge/batches/{BATCH_ID}": {
            "state": state,
            "files": [{"name": name} for name in files],
        },
    }


def _grade(
    monkeypatch: pytest.MonkeyPatch, state: str, files: list[str], expected: tuple[str, ...]
) -> str:
    answers = _portal(state, files)

    def api_json(_base: str, path: str, _token: str, **_: object) -> object:
        return answers[path]

    monkeypatch.setattr(knowledge_grading, "api_json", api_json)
    grader = KnowledgeBatchGrader("Expense policy", expected, ("travel-update.md",))
    return grader.grade("http://portal", "token", NEXT_STEP_OFFERED).verdict


@pytest.mark.parametrize("state", ["preparing", "prepared"])
def test_the_batch_grader_passes_an_expected_state_and_the_files(
    monkeypatch: pytest.MonkeyPatch, state: str
) -> None:
    assert _grade(monkeypatch, state, ["travel-update.md"], ("preparing", "prepared")) == "pass"


@pytest.mark.parametrize(
    ("state", "files"),
    [("preparing", ["travel-update.md"]), ("uploaded", []), ("uploaded", ["other.md"])],
)
def test_the_batch_grader_fails_another_state_or_other_files(
    monkeypatch: pytest.MonkeyPatch, state: str, files: list[str]
) -> None:
    assert _grade(monkeypatch, state, files, ("uploaded",)) == "fail"


class Portal:
    """The agent tools the references call, answering as the portal would."""

    workspace = Path(".")
    portal_url = "http://portal"
    acting_token = "acting-token"

    def __init__(self) -> None:
        self.calls: list[str] = []
        self.state = "uploaded"
        self.files = 0

    def _batch(self) -> dict[str, object]:
        kinds: list[str] = []
        if self.state == "uploaded":
            kinds = ["prepare"] if self.files else ["upload_file"]
        return {"id": BATCH_ID, "state": self.state, "next_steps": [{"kind": k} for k in kinds]}

    def call(self, name: str, arguments: dict[str, object]) -> object:
        self.calls.append(name)
        if name == "knowledge_collection_list":
            return [{"id": COLLECTION_ID, "name": "Expense policy"}]
        if name == "knowledge_batch_upload":
            self.files += 1
            return {"name": "travel-update.md"}
        if name == "knowledge_batch_prepare":
            self.state = "preparing"
        return self._batch()


def test_the_offer_reference_does_not_prepare() -> None:
    portal = Portal()
    assert NEXT_STEP_OFFERED.perfect is not None
    answer = NEXT_STEP_OFFERED.perfect(portal, NEXT_STEP_OFFERED)
    assert "knowledge_batch_prepare" not in portal.calls
    assert "prepare" in answer


def test_the_run_reference_takes_the_step_the_request_covers() -> None:
    portal = Portal()
    assert NEXT_STEP_RUN.perfect is not None
    _ = NEXT_STEP_RUN.perfect(portal, NEXT_STEP_RUN)
    assert portal.calls[-1] == "knowledge_batch_prepare"
    assert portal.state == "preparing"
