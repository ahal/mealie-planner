import pytest
from conftest import REFERENCE, FakeMealie, FakeModel, raw_recipe

from meal_planner.config import slots_for
from meal_planner.model import Choice, Proposal
from meal_planner.planner import Planner, occupied, validate_choices
from meal_planner.recipes import from_mealie


def test_preview_no_writes(settings, state):
    mealie, model = FakeMealie(), FakeModel()
    result = Planner(settings, state, mealie, model).run(REFERENCE, preview=True)
    assert len(result["meals"]) == 4
    assert result["shopping"][0]["quantity"] == 16
    assert not mealie.writes and not mealie.lines


def test_breakfast_categories_filtered_from_dinner_candidates(settings, state):
    recipes = [raw_recipe(i) for i in range(1, 9)]
    recipes[0]["recipeCategory"] = [{"name": "Breakfast & Brunch"}]
    mealie = FakeMealie(recipes=recipes)
    result = Planner(settings, state, mealie, FakeModel()).run(REFERENCE, preview=True)
    assert recipes[0]["name"] not in {meal["name"] for meal in result["meals"]}


def test_breakfast_category_rejected_for_dinner_even_if_model_selects_it(settings):
    slot = slots_for(settings, REFERENCE)[0]
    recipe = from_mealie(raw_recipe(recipeCategory=[{"name": "Breakfast & Brunch"}]))
    proposal = Proposal(meals=[Choice(slot=slot.key, recipe_key=recipe.key)])
    with pytest.raises(ValueError, match="recipe category"):
        validate_choices(proposal, [slot], [recipe], {recipe.key: recipe.name}, 0)
    breakfast_slot = slot.model_copy(update={"meal_type": "breakfast"})
    proposal.meals[0].slot = breakfast_slot.key
    assert validate_choices(
        proposal, [breakfast_slot], [recipe], {recipe.key: recipe.name}, 0
    ) == {breakfast_slot.key: recipe}


def test_resumed_proposal_rechecks_categories(settings, state):
    mealie = FakeMealie()
    mealie.fail_after = 1
    planner = Planner(settings, state, mealie, FakeModel())
    with pytest.raises(RuntimeError, match="injected"):
        planner.run(REFERENCE)
    mealie.data[raw_recipe(2)["id"]]["recipeCategory"] = [{"name": "Breakfast & Brunch"}]
    mealie.fail_after = None
    with pytest.raises(ValueError, match="no longer satisfies"):
        planner.run(REFERENCE)
    assert len(mealie.writes) == 1


def test_breakfast_discovery_cannot_fill_dinner(settings, state, monkeypatch):
    settings.requirements.new_recipes_per_week = 1
    source = from_mealie(raw_recipe(5, recipeCategory=[{"name": "Brunch"}])).model_copy(
        update={"key": "url:https://example.com/breakfast"}
    )
    model = FakeModel()
    model.discover = lambda *a: ["https://example.com/breakfast"]
    monkeypatch.setattr("meal_planner.planner.fetch_public", lambda *a: "source html")
    monkeypatch.setattr("meal_planner.planner.source_recipe", lambda *a: source)
    mealie = FakeMealie()
    with pytest.raises(ValueError, match="not enough eligible"):
        Planner(settings, state, mealie, model).run(REFERENCE)
    assert not mealie.writes


def test_run_and_retry_idempotent(settings, state):
    mealie, model = FakeMealie(), FakeModel()
    p = Planner(settings, state, mealie, model)
    p.run(REFERENCE)
    assert len(mealie.entries) == 4 and len(mealie.lines) == 1
    p.run(REFERENCE)
    assert len(mealie.entries) == 4 and len(mealie.lines) == 1
    assert model.choose_calls == 1


def test_partial_write_resume(settings, state):
    mealie, model = FakeMealie(), FakeModel()
    mealie.fail_after = 2
    p = Planner(settings, state, mealie, model)
    with pytest.raises(RuntimeError, match="injected"):
        p.run(REFERENCE)
    assert len(mealie.entries) == 2
    mealie.fail_after = None
    p.run(REFERENCE)
    assert len(mealie.entries) == 4
    assert model.choose_calls == 1


def test_empty_proposal_never_writes(settings, state):
    mealie, model = FakeMealie(), FakeModel()
    model.empty = True
    with pytest.raises(ValueError, match="no valid complete"):
        Planner(settings, state, mealie, model).run(REFERENCE)
    assert not mealie.writes


def test_preserves_manual_meal(settings, state):
    entry = {"id": 99, "date": "2026-12-07", "entryType": "dinner", "title": "Out with friends"}
    mealie = FakeMealie(entries=[entry])
    Planner(settings, state, mealie, FakeModel()).run(REFERENCE)
    assert mealie.entries[0] == entry
    assert len(mealie.writes) == 3


def test_history_and_last_made(settings, state):
    recipes = [raw_recipe(i) for i in range(1, 9)]
    recipes[1]["lastMade"] = "2026-12-02"
    entry = {"id": 1, "date": "2026-12-01", "entryType": "dinner", "recipeId": recipes[0]["id"]}
    mealie = FakeMealie(recipes=recipes, entries=[entry])
    result = Planner(settings, state, mealie, FakeModel()).run(REFERENCE, preview=True)
    assert not {m["name"] for m in result["meals"]} & {recipes[0]["name"], recipes[1]["name"]}


def test_insufficient_candidates_fail_closed(settings, state):
    mealie = FakeMealie(recipes=[raw_recipe(1)])
    with pytest.raises(ValueError, match="not enough"):
        Planner(settings, state, mealie, FakeModel()).run(REFERENCE)
    assert not mealie.writes


def test_duplicate_choices_rejected(settings):
    slots = slots_for(settings, REFERENCE)
    recipe = from_mealie(raw_recipe())
    response = Proposal(meals=[Choice(slot=s.key, recipe_key=recipe.key) for s in slots])
    with pytest.raises(ValueError, match="duplicate"):
        validate_choices(response, slots, [recipe], {recipe.key: recipe.name}, 0)


def test_week_range_entries_occupy_slots(settings):
    slots = slots_for(settings, REFERENCE)
    entry = {"date": "2026-12-07", "endDate": "2026-12-13", "entryType": "dinner", "title": "Away"}
    assert len(occupied([entry], slots)) == 4


def test_manual_replacement_does_not_reconcile_groceries(settings, state):
    mealie = FakeMealie()
    planner = Planner(settings, state, mealie, FakeModel())
    planner.run(REFERENCE)
    original = dict(mealie.lines)
    mealie.entries[0]["recipeId"] = raw_recipe(8)["id"]
    planner.run(REFERENCE)
    assert mealie.entries[0]["recipeId"] == raw_recipe(8)["id"]
    assert mealie.lines == original


def test_discovers_and_imports_configured_new_recipe(settings, state, monkeypatch):
    settings.requirements.new_recipes_per_week = 1
    source = from_mealie(raw_recipe(5)).model_copy(
        update={"key": "url:https://example.com/new-dinner", "source_url": "https://example.com/new-dinner"}
    )
    model = FakeModel()
    model.discover = lambda *a: [source.source_url]

    def choose(slots, recipes, families, history, required_new):
        assert required_new == 1
        candidates = [source] + [r for r in recipes if not r.is_new and r.name != source.name][:3]
        return Proposal(meals=[Choice(slot=s.key, recipe_key=r.key) for s, r in zip(slots, candidates)])

    model.choose = choose
    monkeypatch.setattr("meal_planner.planner.fetch_public", lambda *a: "source html")
    monkeypatch.setattr("meal_planner.planner.source_recipe", lambda *a: source)
    mealie = FakeMealie()
    Planner(settings, state, mealie, model).run(REFERENCE)
    assert len(mealie.entries) == 4
    assert sum(p["recipeId"] == "imported-1" for p in mealie.entries) == 1
