"""The eval clock exists only in an eval trial's API."""

from collections.abc import Iterator
from datetime import UTC, datetime, timedelta

import pytest
from fastapi import FastAPI
from fastapi.routing import APIRoute
from httpx import ASGITransport, AsyncClient, Response
from pydantic import ValidationError

from app.config import Settings, get_settings
from app.core.users.access import route_permission
from app.eval_clock import EVAL_CLOCK_PATH
from app.main import create_app
from app.shared.clock import get_clock


@pytest.fixture
def settings_env(monkeypatch: pytest.MonkeyPatch) -> Iterator[pytest.MonkeyPatch]:
    monkeypatch.setenv("GARDEN_ENVIRONMENT", "dev")
    monkeypatch.delenv("GARDEN_EVAL_CLOCK", raising=False)
    get_settings.cache_clear()
    yield monkeypatch
    get_settings.cache_clear()


def _paths(app: FastAPI) -> set[str]:
    return {getattr(route, "path", "") for route in app.routes}


async def _move(app: FastAPI, body: dict[str, object]) -> Response:
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        return await client.post(EVAL_CLOCK_PATH, json=body)


@pytest.mark.asyncio
async def test_the_clock_route_does_not_exist_without_the_eval_setting(
    settings_env: pytest.MonkeyPatch,
) -> None:
    settings_env.setenv("GARDEN_EVAL_CLOCK", "false")
    app = create_app()

    assert EVAL_CLOCK_PATH not in _paths(app)
    assert get_clock not in app.dependency_overrides
    response = await _move(app, {"advance_seconds": 60})
    assert response.status_code == 404


@pytest.mark.asyncio
async def test_the_eval_setting_moves_the_clock_the_app_reads(
    settings_env: pytest.MonkeyPatch,
) -> None:
    settings_env.setenv("GARDEN_EVAL_CLOCK", "true")
    app = create_app()
    clock = app.dependency_overrides[get_clock]()
    start = datetime(2027, 3, 1, 9, 0, tzinfo=UTC)

    moved = await _move(app, {"now": start.isoformat()})
    assert moved.status_code == 200
    assert start <= clock.now() < start + timedelta(minutes=1)

    await _move(app, {"advance_seconds": 3600})
    assert clock.now() >= start + timedelta(hours=1)
    assert app.dependency_overrides[get_clock]() is clock
    assert EVAL_CLOCK_PATH not in app.openapi()["paths"]


def _route_methods(app: FastAPI) -> dict[tuple[str, str], APIRoute]:
    return {
        (method, route.path): route
        for route in app.routes
        if isinstance(route, APIRoute)
        for method in route.methods
    }


def test_the_eval_setting_adds_only_the_unguarded_clock_route(
    settings_env: pytest.MonkeyPatch,
) -> None:
    # The architecture tests build the app with the setting off, so they never see this route.
    settings_env.setenv("GARDEN_EVAL_CLOCK", "false")
    without = _route_methods(create_app())
    settings_env.setenv("GARDEN_EVAL_CLOCK", "true")
    get_settings.cache_clear()
    with_clock = _route_methods(create_app())

    added = set(with_clock) - set(without)
    assert added == {("POST", EVAL_CLOCK_PATH)}
    assert route_permission(with_clock["POST", EVAL_CLOCK_PATH]) is None


@pytest.mark.asyncio
async def test_a_time_without_a_zone_is_refused(settings_env: pytest.MonkeyPatch) -> None:
    settings_env.setenv("GARDEN_EVAL_CLOCK", "true")

    response = await _move(create_app(), {"now": "2027-03-01T09:00:00"})

    assert response.status_code == 422


@pytest.mark.parametrize("environment", ["stage", "prod"])
def test_settings_refuse_the_eval_clock_outside_dev(environment: str) -> None:
    with pytest.raises(ValidationError, match="GARDEN_EVAL_CLOCK is only allowed"):
        Settings(
            environment=environment,  # pyright: ignore[reportArgumentType]
            database_url="postgresql+psycopg://unused",
            public_url="https://portal.example",
            fake_oidc=False,
            gen_ai_capture_content="NO_CONTENT",
            eval_clock=True,
        )
