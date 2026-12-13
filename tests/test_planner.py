import httpx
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
    assert (
        validate_choices(proposal, [breakfast_slot], [recipe], {recipe.key: recipe.name}, 0)[
            breakfast_slot.key
        ].main
        == recipe
    )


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
    result = Planner(settings, state, mealie, model).run(REFERENCE, preview=True)
    assert len(result["meals"]) == 4
    assert all(meal["name"] != source.name for meal in result["meals"])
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


class ModelWithSides(FakeModel):
    def review(self, recipes, history):
        for recipe in recipes:
            if recipe.name == "Grilled chicken":
                recipe.meal_role = "main"
            elif recipe.name == "Steamed broccoli":
                recipe.meal_role = "side"
        return super().review(recipes, history)

    def choose(self, slots, recipes, families, history, required_new):
        self.choose_calls += 1
        mains = [r for r in recipes if r.meal_role != "side"]
        sides = [r.key for r in recipes if r.meal_role == "side"]
        return Proposal(
            meals=[
                Choice(slot=s.key, recipe_key=r.key, side_keys=sides if r.meal_role == "main" else [])
                for s, r in zip(slots, mains)
            ]
        )


def recipes_with_sides():
    return [
        raw_recipe(1, name="Grilled chicken"),
        *[raw_recipe(i) for i in range(2, 5)],
        raw_recipe(5, name="Steamed broccoli", totalTime="PT10M"),
    ]


def test_sides_preview_calendar_shopping_and_retry(settings, state):
    mealie = FakeMealie(recipes=recipes_with_sides())
    model = ModelWithSides()
    planner = Planner(settings, state, mealie, model)
    preview = planner.run(REFERENCE, preview=True)
    assert [m["name"] for m in preview["meals"][:2]] == ["Grilled chicken", "Steamed broccoli"]
    assert preview["shopping"][0]["quantity"] == 20
    assert not mealie.writes
    planner.run(REFERENCE)
    assert len(mealie.entries) == 5
    assert len([e for e in mealie.entries if e["date"] == "2026-12-07"]) == 2
    assert {e["recipeScale"] for e in mealie.entries} == {2}
    assert list(mealie.lines.values())[0]["quantity"] == 20
    planner.run(REFERENCE)
    assert len(mealie.entries) == 5
    assert model.choose_calls == 2  # Preview and run; retry uses the persisted proposal.


def test_resume_side_after_main_written(settings, state):
    mealie = FakeMealie(recipes=recipes_with_sides())
    planner = Planner(settings, state, mealie, ModelWithSides())
    mealie.fail_after = 1
    with pytest.raises(RuntimeError, match="injected"):
        planner.run(REFERENCE)
    assert len(mealie.entries) == 1
    preview = planner.run(REFERENCE, preview=True)
    assert len(preview["meals"]) == 5
    assert preview["shopping"][0]["quantity"] == 20
    mealie.fail_after = None
    planner.run(REFERENCE)
    assert len(mealie.entries) == 5
    assert list(mealie.lines.values())[0]["quantity"] == 20


def test_manual_main_replacement_prevents_resuming_side(settings, state):
    mealie = FakeMealie(recipes=recipes_with_sides())
    planner = Planner(settings, state, mealie, ModelWithSides())
    mealie.fail_after = 1
    with pytest.raises(RuntimeError, match="injected"):
        planner.run(REFERENCE)
    mealie.entries[0]["recipeId"] = raw_recipe(2)["id"]
    mealie.fail_after = None
    planner.run(REFERENCE)
    assert len(mealie.entries) == 4
    assert not any(e["recipeId"] == raw_recipe(5)["id"] for e in mealie.entries)


@pytest.mark.parametrize(
    "case, message",
    [
        ("missing", "mains need sides"),
        ("complete", "complete meals must not"),
        ("side_main", "side recipe cannot"),
        ("unknown", "unknown or excluded"),
        ("duplicate", "duplicate components"),
        ("wrong_role", "invalid side"),
        ("breakfast", "recipe category"),
    ],
)
def test_invalid_side_proposals(settings, case, message):
    slot = slots_for(settings, REFERENCE)[0]
    main = from_mealie(raw_recipe(1)).model_copy(update={"meal_role": "main"})
    side = from_mealie(raw_recipe(2, totalTime="PT10M")).model_copy(update={"meal_role": "side"})
    side_keys = [side.key]
    if case == "missing":
        side_keys = []
    elif case == "complete":
        main.meal_role = "complete"
    elif case == "side_main":
        main.meal_role = "side"
    elif case == "unknown":
        side_keys = ["unknown"]
    elif case == "duplicate":
        side_keys = [side.key, side.key]
    elif case == "wrong_role":
        side.meal_role = "complete"
    elif case == "breakfast":
        side.categories = ["Breakfast"]
    proposal = Proposal(meals=[Choice(slot=slot.key, recipe_key=main.key, side_keys=side_keys)])
    with pytest.raises(ValueError, match=message):
        validate_choices(proposal, [slot], [main, side], {main.key: main.name, side.key: side.name}, 0)


def test_discovers_sides_without_counting_them_as_new_mains(settings, state, monkeypatch):
    recipes = recipes_with_sides()
    source = from_mealie(recipes[-1]).model_copy(
        update={"key": "url:https://example.com/broccoli", "source_url": "https://example.com/broccoli"}
    )
    mealie = FakeMealie(recipes=recipes[:-1])
    model = ModelWithSides()
    calls = []

    def discover(count, history, seen, *, sides=False):
        calls.append(sides)
        return [source.source_url]

    model.discover = discover
    monkeypatch.setattr("meal_planner.planner.fetch_public", lambda *a: "source html")
    monkeypatch.setattr("meal_planner.planner.source_recipe", lambda *a: source)
    planner = Planner(settings, state, mealie, model)
    result = planner.run(REFERENCE, preview=True)
    assert calls == [True]
    assert len(result["meals"]) == 5
    assert result["meals"][1]["name"] == "Steamed broccoli"
    assert not mealie.writes
    planner.run(REFERENCE)
    assert len(mealie.entries) == 5
    assert mealie.entries[1]["recipeId"] == "imported-1"
    assert list(mealie.lines.values())[0]["quantity"] == 20
    planner.run(REFERENCE)
    assert len(mealie.entries) == 5


def test_side_only_candidates_cannot_fill_main_slots(settings, state):
    mealie = FakeMealie(recipes=[raw_recipe(1, name="Steamed broccoli")])
    with pytest.raises(ValueError, match="not enough eligible"):
        Planner(settings, state, mealie, ModelWithSides()).run(REFERENCE)
    assert not mealie.writes


def test_changed_side_ingredients_block_resume(settings, state):
    mealie = FakeMealie(recipes=recipes_with_sides())
    planner = Planner(settings, state, mealie, ModelWithSides())
    mealie.fail_after = 1
    with pytest.raises(RuntimeError, match="injected"):
        planner.run(REFERENCE)
    mealie.data[raw_recipe(5)["id"]]["recipeIngredient"] = [{"note": "shrimp"}]
    mealie.fail_after = None
    with pytest.raises(ValueError, match="no longer satisfies"):
        planner.run(REFERENCE)
    assert len(mealie.entries) == 1


def test_run_saves_roles_but_preview_does_not(settings, state):
    mealie = FakeMealie(recipes=recipes_with_sides())
    planner = Planner(settings, state, mealie, ModelWithSides())
    planner.run(REFERENCE, preview=True)
    assert all("extras" not in r for r in mealie.data.values())
    planner.run(REFERENCE)
    assert mealie.data[raw_recipe(1)["id"]]["extras"]["meal_planner_role"] == "main"
    assert mealie.data[raw_recipe(5)["id"]]["extras"]["meal_planner_role"] == "side"


def test_unclassified_keeps_standalone_behavior(settings, state):
    # No role from metadata or review: the previous one-recipe-per-slot behavior is retained.
    mealie = FakeMealie()
    result = Planner(settings, state, mealie, FakeModel()).run(REFERENCE)
    assert len(result["meals"]) == 4
    assert all("extras" not in r for r in mealie.data.values())


def test_manual_role_override_revalidated_on_resume(settings, state):
    mealie = FakeMealie(recipes=recipes_with_sides())
    planner = Planner(settings, state, mealie, ModelWithSides())
    mealie.fail_after = 1
    with pytest.raises(RuntimeError, match="injected"):
        planner.run(REFERENCE)
    mealie.data[raw_recipe(1)["id"]]["extras"]["meal_planner_role"] = "complete"
    mealie.fail_after = None
    # Keep the real review behavior of honoring metadata for this retry.
    planner.model.review = FakeModel().review
    with pytest.raises(ValueError, match="complete meals must not"):
        planner.run(REFERENCE)
    assert len(mealie.entries) == 1


def test_side_recipe_can_fill_explicit_side_slot(settings):
    slot = slots_for(settings, REFERENCE)[0].model_copy(update={"meal_type": "side"})
    recipe = from_mealie(raw_recipe()).model_copy(update={"meal_role": "side"})
    proposal = Proposal(meals=[Choice(slot=slot.key, recipe_key=recipe.key)])
    assert validate_choices(proposal, [slot], [recipe], {recipe.key: recipe.name}, 0)[slot.key].main == recipe


def test_longer_saved_recipes_fill_week_without_relaxing_ingredients(settings, state):
    recipes = [raw_recipe(i, totalTime="PT60M") for i in range(1, 6)]
    recipes[0]["recipeIngredient"] = [{"note": "shrimp"}]
    mealie = FakeMealie(recipes=recipes)
    result = Planner(settings, state, mealie, FakeModel()).run(REFERENCE)
    assert len(result["meals"]) == 4
    assert recipes[0]["id"] not in {m["recipe_id"] for m in result["meals"]}


def test_longer_main_and_side_combination_is_valid(settings):
    slot = slots_for(settings, REFERENCE)[0]
    main = from_mealie(raw_recipe(1, totalTime="PT40M")).model_copy(update={"meal_role": "main"})
    side = from_mealie(raw_recipe(2, totalTime="PT20M")).model_copy(update={"meal_role": "side"})
    proposal = Proposal(meals=[Choice(slot=slot.key, recipe_key=main.key, side_keys=[side.key])])
    selected = validate_choices(proposal, [slot], [main, side], {main.key: main.name}, 0)
    assert selected[slot.key].sides == [side]


def test_discovery_fills_shortage_with_longer_recipes_after_failed_sources(
    settings, state, monkeypatch, caplog
):
    sources = [
        from_mealie(raw_recipe(i, totalTime="PT60M")).model_copy(
            update={"key": f"url:https://example.com/new-{i}", "source_url": f"https://example.com/new-{i}"}
        )
        for i in (3, 4)
    ]
    model = FakeModel()
    discoveries = iter([["https://example.com/bad"], [r.source_url for r in sources]])
    model.discover = lambda *a: next(discoveries)
    monkeypatch.setattr("meal_planner.planner.fetch_public", lambda *a: "source html")

    def parse(url, html):
        if url.endswith("/bad"):
            raise ValueError("source recipe has no photo")
        return next(r for r in sources if r.source_url == url)

    monkeypatch.setattr("meal_planner.planner.source_recipe", parse)
    mealie = FakeMealie(recipes=[raw_recipe(1), raw_recipe(2)])
    with caplog.at_level("INFO"):
        result = Planner(settings, state, mealie, model).run(REFERENCE)
    assert len(result["meals"]) == 4
    assert sum(m["recipe_id"].startswith("imported-") for m in result["meals"]) == 2
    assert "https://example.com/bad" in caplog.text and "no photo" in caplog.text


def test_failed_discovery_uses_saved_recipes_and_logs_http_detail(settings, state, monkeypatch, caplog):
    settings.requirements.new_recipes_per_week = 1
    settings.runtime.max_discovery_urls = 1
    url = "https://example.com/blocked-recipe"
    model = FakeModel()
    model.discover = lambda *a: [url]

    def fetch(*args):
        response = httpx.Response(403, request=httpx.Request("GET", url))
        response.raise_for_status()

    monkeypatch.setattr("meal_planner.planner.fetch_public", fetch)
    mealie = FakeMealie()
    with caplog.at_level("INFO"):
        result = Planner(settings, state, mealie, model).run(REFERENCE)
    assert len(result["meals"]) == 4
    assert url in caplog.text and "403" in caplog.text
    assert "wanted 1" in caplog.text
    assert all(not m["recipe_id"].startswith("imported-") for m in result["meals"])
