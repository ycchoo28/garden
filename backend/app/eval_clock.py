"""The movable clock of an agent eval trial.

`create_app` installs it only when GARDEN_EVAL_CLOCK is on, which settings refuse outside dev.
It replaces the clock every request reads, so the agent, the task's fixtures and the graders all
see the same moved time. Time keeps running from wherever it was set.

Only requests read it. Background jobs, such as knowledge batch preparation, run in the worker and
keep the real time, and so do database defaults such as `now()` (ADR 0036).

The move route is the one route with no `op(...)` and no `require(...)`: it is no operation of
the product, and settings refuse it outside dev. `tests/test_eval_clock.py` checks that it is the
only route the setting adds.
"""

from datetime import UTC, datetime, timedelta

from fastapi import FastAPI
from pydantic import AwareDatetime, BaseModel

from app.shared.clock import get_clock

EVAL_CLOCK_PATH = "/api/internal/eval-clock"


class ClockMove(BaseModel):
    """Set the time, advance it, or both: the advance is counted from the set time."""

    now: AwareDatetime | None = None
    advance_seconds: float = 0


class ClockReading(BaseModel):
    now: datetime


class OffsetClock:
    def __init__(self) -> None:
        self._offset = timedelta()

    def now(self) -> datetime:
        return datetime.now(UTC) + self._offset

    def move(self, move: ClockMove) -> None:
        if move.now is not None:
            self._offset = move.now - datetime.now(UTC)
        self._offset += timedelta(seconds=move.advance_seconds)


def install_eval_clock(app: FastAPI) -> None:
    clock = OffsetClock()
    app.dependency_overrides[get_clock] = lambda: clock

    # Not part of the contract: it is no operation of the product, and no agent tool.
    @app.post(EVAL_CLOCK_PATH, include_in_schema=False)
    async def move_clock(move: ClockMove) -> ClockReading:
        clock.move(move)
        return ClockReading(now=clock.now())
