from __future__ import annotations

import os
from datetime import date, timedelta
from pathlib import Path
from typing import Literal
from zoneinfo import ZoneInfo

import yaml
from croniter import croniter
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

DAYS = ("monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday")
MEALS = {"breakfast", "lunch", "dinner", "side", "dessert", "snack", "drink"}


def weekday(value: str) -> str:
    for day in DAYS:
        if value in (day, day[:3]):
            return day
    raise ValueError("weekday must be a lowercase full name or three-letter abbreviation")


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)


class Schedule(Strict):
    cron: str = "0 9 * * 0"
    timezone: str = "UTC"
    catch_up: bool = False
    catch_up_max_hours: float = Field(default=24, gt=0, le=168)
    poll_seconds: int = Field(default=20, ge=1, le=60)

    @model_validator(mode="after")
    def valid(self):
        ZoneInfo(self.timezone)
        if len(self.cron.split()) != 5 or not croniter.is_valid(self.cron):
            raise ValueError("schedule.cron must be a valid five-field cron expression")
        return self


class Override(Strict):
    servings: float | None = Field(default=None, gt=0)
    max_total_minutes: int | None = Field(default=None, gt=0)


class Meal(Strict):
    days: list[str] = Field(min_length=1, max_length=7)
    servings: float = Field(gt=0)
    max_total_minutes: int = Field(gt=0)
    overrides: dict[str, Override] = Field(default_factory=dict)

    @field_validator("days")
    @classmethod
    def normalize_days(cls, values):
        return [weekday(value) for value in values]

    @field_validator("overrides")
    @classmethod
    def normalize_overrides(cls, values):
        result = {}
        for key, override in values.items():
            day = weekday(key)
            if day in result:
                raise ValueError("overrides must contain unique weekdays")
            result[day] = override
        return result

    @model_validator(mode="after")
    def valid(self):
        if len(set(self.days)) != len(self.days) or set(self.days) - set(DAYS):
            raise ValueError("days must contain unique weekdays")
        if set(self.overrides) - set(self.days):
            raise ValueError("overrides must refer to configured meal days")
        return self


class Planning(Strict):
    week_offset: int = Field(default=1, ge=0, le=52)
    week_starts_on: str = "monday"
    meals: dict[str, Meal]

    @field_validator("week_starts_on")
    @classmethod
    def normalize_week_start(cls, value):
        return weekday(value)

    @model_validator(mode="after")
    def valid(self):
        if self.week_starts_on not in DAYS or not self.meals or set(self.meals) - MEALS:
            raise ValueError("invalid week start or meal type")
        return self


class Requirements(Strict):
    excluded_ingredients: list[str] = Field(default_factory=list)
    ingredient_aliases: dict[str, list[str]] = Field(default_factory=dict)
    ambiguous_ingredients: list[str] = Field(
        default_factory=lambda: [
            "seafood",
            "seafood stock",
            "seafood broth",
            "fish sauce",
            "curry paste",
            "surimi",
            "dashi",
            "bouillon",
            "mixed stock",
            "mixed broth",
        ]
    )
    excluded_recipe_ids: list[str] = Field(default_factory=list)
    preferences: list[str] = Field(default_factory=list)
    disliked_ingredients: list[str] = Field(default_factory=list)
    preferred_cuisines: list[str] = Field(default_factory=list)
    avoid_repeats_days: int = Field(default=21, ge=0, le=366)
    history_sources: list[Literal["calendar", "last_made"]] = Field(
        default_factory=lambda: ["calendar", "last_made"]
    )
    new_recipes_per_week: int = Field(default=1, ge=0, le=49)


class Shopping(Strict):
    enabled: bool = True
    separate_list_per_week: bool = True
    list_name: str = "Meals"
    subtract_pantry: Literal[False] = False


class API(Strict):
    url: str
    token_env: str
    token_file: str | None = None

    def secret(self) -> str:
        value = (
            Path(self.token_file).read_text().strip() if self.token_file else os.getenv(self.token_env, "")
        )
        if not value:
            raise ValueError(f"missing credential: {self.token_file or self.token_env}")
        return value


class Model(API):
    url: str = "https://api.openai.com/v1"
    token_env: str = "OPENAI_API_KEY"
    model: str
    max_calls: int = Field(default=16, ge=1, le=100)
    max_output_tokens: int = Field(default=8000, ge=100, le=32000)
    max_input_chars: int = Field(default=250000, ge=1000, le=1000000)


class Runtime(Strict):
    state_dir: str = "/data"
    log_level: Literal["DEBUG", "INFO", "WARNING", "ERROR"] = "INFO"
    request_timeout_seconds: int = Field(default=90, ge=1, le=300)
    execution_timeout_seconds: int = Field(default=1800, ge=10, le=14400)
    read_retries: int = Field(default=2, ge=0, le=5)
    max_candidates: int = Field(default=150, ge=1, le=1000)
    max_discovery_urls: int = Field(default=12, ge=1, le=100)


class Settings(Strict):
    schedule: Schedule = Field(default_factory=Schedule)
    planning: Planning
    household: dict[str, str | int] = Field(default_factory=dict)
    requirements: Requirements = Field(default_factory=Requirements)
    shopping: Shopping = Field(default_factory=Shopping)
    mealie: API
    model: Model
    runtime: Runtime = Field(default_factory=Runtime)

    @model_validator(mode="after")
    def valid(self):
        count = sum(len(m.days) for m in self.planning.meals.values())
        if self.requirements.new_recipes_per_week > count:
            raise ValueError("new recipe count exceeds number of meal slots")
        for endpoint in (self.mealie.url, self.model.url):
            if not endpoint.startswith(("http://", "https://")):
                raise ValueError("API URLs must use HTTP or HTTPS")
        return self


class Slot(Strict):
    date: date
    meal_type: str
    servings: float
    max_total_minutes: int

    @property
    def key(self) -> str:
        return f"{self.date}:{self.meal_type}"


def load(path: str | Path) -> Settings:
    with Path(path).open() as f:
        return Settings.model_validate(yaml.safe_load(f))


def slots_for(settings: Settings, reference: date) -> list[Slot]:
    start = (
        reference
        - timedelta(days=(reference.weekday() - DAYS.index(settings.planning.week_starts_on)) % 7)
        + timedelta(weeks=settings.planning.week_offset)
    )
    slots = []
    for kind, meal in settings.planning.meals.items():
        for day in meal.days:
            when = start + timedelta(days=(DAYS.index(day) - start.weekday()) % 7)
            override = meal.overrides.get(day, Override())
            slots.append(
                Slot(
                    date=when,
                    meal_type=kind,
                    servings=override.servings or meal.servings,
                    max_total_minutes=override.max_total_minutes or meal.max_total_minutes,
                )
            )
    return sorted(slots, key=lambda s: s.key)
