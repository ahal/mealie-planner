import json

import pytest
from conftest import raw_recipe

from meal_planner.recipes import exclusion_reason, from_mealie, near_duplicate, shopping_lines
from meal_planner.sources import source_recipe


@pytest.mark.parametrize("ingredient", ["2 prawns", "oyster sauce", "shrimp paste", "crab meat", "belacan"])
def test_shellfish(ingredient, recipe, settings):
    recipe.ingredients = [{"note": ingredient}]
    assert exclusion_reason(recipe, settings.requirements) == "excluded ingredient"


def test_alias_and_ambiguity(recipe, settings):
    settings.requirements.excluded_ingredients = ["sesame"]
    settings.requirements.ingredient_aliases = {"sesame": ["tahini"]}
    recipe.ingredients = [{"note": "1 tbsp tahini"}]
    assert exclusion_reason(recipe, settings.requirements)
    recipe.ingredients = [{"note": "1 cup seafood stock"}]
    assert exclusion_reason(recipe, settings.requirements)


def test_missing_content_rejected(recipe, settings):
    recipe.ingredients = [{"note": ""}]
    assert exclusion_reason(recipe, settings.requirements)
    with pytest.raises(ValueError):
        from_mealie(raw_recipe(totalTime=None))


def test_structured_food_cannot_hide_excluded_ingredient(recipe, settings):
    recipe.ingredients = [{"display": "1 cup sauce", "food": {"name": "oyster sauce"}}]
    assert exclusion_reason(recipe, settings.requirements) == "excluded ingredient"


def test_groceries_scaled_and_exact_units(recipe):
    lines = shopping_lines([(recipe, 4), (recipe, 2)])
    assert len(lines) == 1
    assert lines[0]["quantity"] == 6
    other = recipe.model_copy(deep=True)
    other.ingredients[0]["unit"]["id"] = "grams"
    assert len(shopping_lines([(recipe, 4), (other, 4)])) == 2


def test_unparsed_line_has_multiplier(recipe):
    recipe.ingredients = [{"note": "1 can beans"}]
    line = shopping_lines([(recipe, 4)])[0]
    assert "REVIEW" in line["note"]
    assert "by 2" in line["note"]


def test_near_duplicates():
    assert near_duplicate("Easy chicken quesadilla", "30 minute chicken quesadilla")
    assert not near_duplicate("Lentil soup", "Chicken quesadilla")


def test_source_extracts_real_recipe():
    source = {
        "@type": "Recipe",
        "name": "Beans",
        "recipeYield": "4 servings",
        "totalTime": "PT25M",
        "image": "/beans.jpg",
        "recipeIngredient": ["2 cans beans"],
        "recipeInstructions": [{"@type": "HowToSection", "itemListElement": [{"text": "Heat beans"}]}],
    }
    html = '<script type="application/ld+json">' + json.dumps({"@graph": [source]}) + "</script>"
    recipe = source_recipe("https://example.com/beans", html)
    assert recipe.servings == 4 and recipe.total_minutes == 25
    assert recipe.image == "https://example.com/beans.jpg"
    assert recipe.instructions == ["Heat beans"]
    with pytest.raises(ValueError):
        source_recipe("https://example.com/beans", "<html>No structured recipe</html>")
