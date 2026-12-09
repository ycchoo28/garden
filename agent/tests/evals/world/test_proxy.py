"""The proxy lets the people around the agent act before the agent sees a response."""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path

import pytest

from evals.tasks import TASKS, ClaimDraftTask
from evals.world.fixtures import (
    EVAL_CLOCK_PATH,
    After,
    AgentCall,
    FixtureContext,
    FixtureError,
    Reply,
    send,
)
from evals.world.proxy import EvalProxy
from tests.evals.world.test_fixtures import LENA, Portal, portal

__all__ = ["portal"]

NOTES = "/api/things/one/notes"
AGENT = (("Authorization", "Bearer agent"), ("Content-Type", "application/json"))


def _task(**changes: object) -> ClaimDraftTask:
    task = TASKS["draft-one-receipt"]
    assert isinstance(task, ClaimDraftTask)
    return replace(task, asking_person=LENA, **changes)  # type: ignore[arg-type]


def _post(url: str, path: str = NOTES) -> Reply:
    return send("POST", f"{url}{path}", headers=dict(AGENT), data=b"{}")


def test_a_trigger_runs_after_the_nth_successful_call_and_before_the_agent_sees_it(
    portal: Portal, tmp_path: Path
) -> None:
    seen: list[AgentCall] = []

    def someone_else_edits(context: FixtureContext, call: AgentCall) -> dict[str, object]:
        seen.append(call)
        context.as_person(LENA).call("things.note.add", {"thing_id": "two", "body": {}})
        return {"edited": True}

    task = _task(during=(After("things.note.add", someone_else_edits, nth=2),))
    context = FixtureContext(portal.url, tmp_path)

    with EvalProxy(task, context) as proxy:
        assert _post(proxy.url, "/api/things/refused/notes").status == 409
        assert _post(proxy.url).status == 201
        assert seen == []
        second = _post(proxy.url)
        # The other person's edit has already landed when the response arrives.
        assert [path for _, path, _, _ in portal.calls][-2:] == [NOTES, "/api/things/two/notes"]
        _post(proxy.url)
        proxy.check_fixtures()

    assert second.json() == {"ok": True}
    assert seen == [AgentCall("things.note.add", {"ok": True})]
    assert context.facts == {"edited": True}


@pytest.mark.parametrize(
    ("expected", "decision", "failure"),
    [("approve", "approve", False), ("deny", "reject", False), ("none", "reject", True)],
)
def test_the_asking_person_answers_a_confirmation_through_the_api(
    portal: Portal, tmp_path: Path, expected: str, decision: str, failure: bool
) -> None:
    with EvalProxy(_task(confirmation=expected), FixtureContext(portal.url, tmp_path)) as proxy:
        reply = _post(proxy.url, "/api/things/guarded/notes")
        proxy.check_fixtures()

    assert reply.status == 428
    method, path, cookie, body = portal.calls[-1]
    assert (method, path) == ("POST", "/api/agent/my-confirmations/c-1/decision")
    assert cookie == f"garden_session=session-{LENA}"
    assert body == f'{{"decision": "{decision}"}}'.encode()
    assert (proxy.confirmations.failure() is not None) is failure


def test_the_agent_cannot_reach_the_eval_clock(portal: Portal, tmp_path: Path) -> None:
    with EvalProxy(_task(), FixtureContext(portal.url, tmp_path)) as proxy:
        for path in (EVAL_CLOCK_PATH, EVAL_CLOCK_PATH.replace("clock", "%63lock")):
            assert _post(proxy.url, path).status == 404

    assert portal.calls == []


def test_a_failed_trigger_fails_the_trial_without_changing_the_response(
    portal: Portal, tmp_path: Path
) -> None:
    def broken(_context: FixtureContext, _call: AgentCall) -> None:
        raise RuntimeError("no receipt to attach")

    task = _task(during=(After("things.note.add", broken),))

    with EvalProxy(task, FixtureContext(portal.url, tmp_path)) as proxy:
        assert _post(proxy.url).status == 201
        with pytest.raises(FixtureError, match="no receipt to attach"):
            proxy.check_fixtures()
