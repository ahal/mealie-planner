from datetime import UTC, datetime

import pytest
from conftest import REFERENCE
from pydantic import ValidationError

from meal_planner.config import Override, Schedule, Settings, slots_for
from meal_planner.scheduler import due


def test_week_offsets_and_overrides(settings):
    slots = slots_for(settings, REFERENCE)
    assert [s.date.day for s in slots] == [7, 8, 9, 10]
    settings.planning.meals["dinner"].overrides["monday"] = Override(servings=6, max_total_minutes=15)
    assert slots_for(settings, REFERENCE)[0].servings == 6
    assert slots_for(settings, REFERENCE)[0].max_total_minutes == 15
    raw = settings.model_dump()
    raw["planning"]["meals"]["dinner"]["overrides"]["monday"] = {"bad": True}
    # Revalidate configuration rather than allowing malformed overrides into execution.
    with pytest.raises(ValidationError):
        Settings.model_validate(raw)


@pytest.mark.parametrize("cron", ["bad", "0 99 * * *", "* * * * * *"])
def test_invalid_cron(cron):
    with pytest.raises((ValueError, ValidationError)):
        Schedule(cron=cron)


def test_invalid_timezone():
    with pytest.raises(Exception):
        Schedule(timezone="Mars/Nowhere")


def test_unknown_fields_and_contradiction(settings):
    raw = settings.model_dump()
    raw["requirements"]["ignore_allergies"] = True
    with pytest.raises(ValidationError):
        Settings.model_validate(raw)
    raw = settings.model_dump()
    raw["requirements"]["new_recipes_per_week"] = 5
    with pytest.raises(ValidationError):
        Settings.model_validate(raw)


def test_schedule_utc_to_local(settings, state):
    _, _, matches = due(settings, state, datetime(2026, 12, 6, 14, tzinfo=UTC))
    assert len(matches) == 1
    assert matches[0][1].endswith("2026-12-06T09:00:00")


def test_dst_repeated_hour_only_once(settings, state):
    settings.schedule.cron = "30 1 * * *"
    key, cursor, first = due(settings, state, datetime(2026, 11, 1, 5, 30, tzinfo=UTC))
    state.set(first[0][1], True)
    state.set(key, cursor.isoformat())
    _, _, second = due(settings, state, datetime(2026, 11, 1, 6, 30, tzinfo=UTC))
    assert not second


def test_dst_nonexistent_time_skipped(settings, state):
    settings.schedule.cron = "30 2 * * *"
    settings.schedule.catch_up = True
    key, _, _ = due(settings, state, datetime(2026, 3, 8, 6, tzinfo=UTC))
    state.set(key, "2026-03-08T06:00:00+00:00")
    _, _, matches = due(settings, state, datetime(2026, 3, 8, 9, tzinfo=UTC))
    assert not matches


def test_catch_up_latest_only(settings, state):
    settings.schedule.cron = "0 * * * *"
    settings.schedule.catch_up = True
    key, _, _ = due(settings, state, datetime(2026, 12, 6, 10, tzinfo=UTC))
    state.set(key, "2026-12-06T09:00:00+00:00")
    _, _, matches = due(settings, state, datetime(2026, 12, 6, 13, 12, tzinfo=UTC))
    assert len(matches) == 1
    assert matches[0][0].hour == 13
    settings.schedule.catch_up = False
    assert not due(settings, state, datetime(2026, 12, 6, 13, 12, tzinfo=UTC))[2]
