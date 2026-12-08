from copy import deepcopy
from datetime import date

import pytest

from meal_planner.config import Settings
from meal_planner.model import Choice, Proposal
from meal_planner.recipes import MEAL_ROLE_KEY, from_mealie
from meal_planner.state import State


@pytest.fixture
def settings(tmp_path):
    return Settings.model_validate(
        {
            "schedule": {"timezone": "America/Toronto"},
            "planning": {
                "meals": {
                    "dinner": {
                        "days": ["monday", "tuesday", "wednesday", "thursday"],
                        "servings": 4,
                        "max_total_minutes": 30,
                    }
                }
            },
            "requirements": {"excluded_ingredients": ["shellfish"], "new_recipes_per_week": 0},
            "mealie": {"url": "http://mealie:9000", "token_env": "TEST_MEALIE_TOKEN"},
            "model": {"model": "test", "token_env": "TEST_MODEL_TOKEN"},
            "runtime": {"state_dir": str(tmp_path), "read_retries": 0},
        }
    )


@pytest.fixture
def state(tmp_path):
    store = State(str(tmp_path))
    yield store
    store.close()


def raw_recipe(index=1, **changes):
    return {
        "id": f"00000000-0000-0000-0000-{index:012d}",
        "slug": f"recipe-{index}",
        "name": [
            "Chicken quesadilla",
            "Lentil soup",
            "Beef stir fry",
            "Baked potato",
            "Tofu curry",
            "Salmon rice bowl",
            "Cheese pizza",
            "Egg fried noodles",
        ][index - 1],
        "recipeServings": 2,
        "totalTime": "PT20M",
        "image": "version",
        "orgURL": f"https://example.com/recipe-{index}",
        "recipeIngredient": [
            {
                "quantity": 2,
                "food": {"id": "food-1", "name": "carrot"},
                "unit": {"id": "unit-1", "name": "piece"},
                "display": "2 carrots",
            }
        ],
        "recipeInstructions": [{"text": "Cook for twenty minutes."}],
        **changes,
    }


@pytest.fixture
def recipe():
    return from_mealie(raw_recipe())


class FakeMealie:
    def __init__(self, recipes=None, entries=None):
        self.data = {r["id"]: deepcopy(r) for r in recipes or [raw_recipe(i) for i in range(1, 9)]}
        self.entries = deepcopy(entries or [])
        self.writes = []
        self.lines = {}
        self.fail_after = None

    def recipes(self):
        return list(self.data.values())

    def recipe(self, key):
        return deepcopy(self.data[key])

    def plans(self, start, end):
        return [deepcopy(p) for p in self.entries if str(start) <= p["date"] <= str(end)]

    def save_meal(self, slot, recipe, marker, *, companion_of=None):
        for p in self.entries:
            if p.get("text") == marker:
                return p
            if companion_of is None and p["date"] == str(slot.date) and p["entryType"] == slot.meal_type:
                return p
        if self.fail_after is not None and len(self.writes) >= self.fail_after:
            raise RuntimeError("injected failure")
        entry = {
            "id": len(self.entries) + 1,
            "date": str(slot.date),
            "entryType": slot.meal_type,
            "recipeId": recipe.key,
            "recipeScale": slot.servings / recipe.servings,
            "text": marker,
        }
        self.entries.append(entry)
        self.writes.append(entry)
        return entry

    def remember_meal_role(self, recipe):
        if recipe.meal_role is not None:
            self.data[recipe.key].setdefault("extras", {}).setdefault(MEAL_ROLE_KEY, recipe.meal_role)

    def list_for(self, name, marker):
        return {"id": "list-1"}

    def save_line(self, list_id, line, marker):
        self.lines.setdefault(marker, deepcopy(line))

    def import_recipe(self, recipe):
        existing = next((r for r in self.data.values() if r.get("orgURL") == recipe.source_url), None)
        key = (
            existing["id"]
            if existing
            else f"imported-{1 + sum(k.startswith('imported-') for k in self.data)}"
        )
        result = recipe.model_copy(update={"key": key})
        self.data[result.key] = {
            **raw_recipe(),
            "id": result.key,
            "name": recipe.name,
            "orgURL": recipe.source_url,
            "recipeServings": recipe.servings,
            "totalTime": f"PT{recipe.total_minutes:g}M",
            "recipeIngredient": deepcopy(recipe.ingredients),
            "recipeInstructions": [{"text": t} for t in recipe.instructions],
            "recipeCategory": [{"name": c} for c in recipe.categories],
        }
        return result


class FakeModel:
    def __init__(self):
        self.usage = {}
        self.choose_calls = 0
        self.empty = False

    def review(self, recipes, history):
        return {r.key: r.name for r in recipes}

    def discover(self, count, history, seen):
        return []

    def choose(self, slots, recipes, families, history, required_new):
        self.choose_calls += 1
        return Proposal(
            meals=[] if self.empty else [Choice(slot=s.key, recipe_key=r.key) for s, r in zip(slots, recipes)]
        )


REFERENCE = date(2026, 12, 6)
