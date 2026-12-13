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


def test_text_quantity_is_scaled(recipe):
    recipe.ingredients = [{"note": "1 can beans"}]
    line = shopping_lines([(recipe, 4)])[0]
    assert line == {"quantity": 2, "note": "can beans"}


@pytest.mark.parametrize(
    "text, quantity, note",
    [
        ("12 eggs", 8, "eggs"),
        ("1 1/2 cups shredded cheddar cheese", 1, "cups shredded cheddar cheese"),
        ("1½ cups shredded cheddar cheese", 1, "cups shredded cheddar cheese"),
        ("¾ cup water", 0.5, "cups water"),
        ("1/4 cup water", 1 / 6, "cups water"),
        ("1 to 2 cups salsa", 0, "2/3–1 1/3 cups salsa"),
        ("2–3 tablespoons oil", 0, "1 1/3–2 tbsp oil"),
        ("4 (6-ounce) cod fillets", 8 / 3, "(6-ounce) cod fillets"),
        ("salt and black pepper (to taste)", 0, "salt and black pepper (to taste)"),
        (
            "Pasta or Italian rolls, for serving (optional)",
            0,
            "Pasta or Italian rolls, for serving (optional)",
        ),
    ],
)
def test_text_groceries_scaled_to_four_of_six_servings(recipe, text, quantity, note):
    recipe.servings = 6
    recipe.ingredients = [{"note": text}]
    assert shopping_lines([(recipe, 4)])[0] == {"quantity": quantity, "note": note}


def test_text_groceries_merge_matching_units_but_preserve_preparation(recipe):
    recipe.ingredients = [
        {"note": "2 tablespoons extra-virgin olive oil"},
        {"note": "1 tbsp extra-virgin olive oil"},
        {"note": "1 cup extra-virgin olive oil"},
        {"note": "1 tbsp extra-virgin olive oil, divided"},
    ]
    assert shopping_lines([(recipe, 2), (recipe, 2)]) == [
        {"quantity": 6, "note": "tbsp extra-virgin olive oil"},
        {"quantity": 2, "note": "cups extra-virgin olive oil"},
        {"quantity": 2, "note": "tbsp extra-virgin olive oil, divided"},
    ]


def test_text_ranges_are_not_silently_deduplicated(recipe):
    recipe.ingredients = [{"note": "1 to 2 cups salsa"}]
    assert len(shopping_lines([(recipe, 2), (recipe, 2)])) == 2


def test_ambiguous_text_has_short_review_note(recipe):
    recipe.servings = 6
    recipe.ingredients = [{"note": "2x400g cans tomatoes"}]
    assert shopping_lines([(recipe, 4)]) == [
        {"quantity": 0, "note": "2x400g cans tomatoes (review quantity: ×2/3)"}
    ]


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
        "recipeCategory": "Breakfast & Brunch",
        "recipeInstructions": [{"@type": "HowToSection", "itemListElement": [{"text": "Heat beans"}]}],
    }
    html = '<script type="application/ld+json">' + json.dumps({"@graph": [source]}) + "</script>"
    recipe = source_recipe("https://example.com/beans", html)
    assert recipe.servings == 4 and recipe.total_minutes == 25
    assert recipe.image == "https://example.com/beans.jpg"
    assert recipe.instructions == ["Heat beans"]
    assert recipe.categories == ["Breakfast & Brunch"]
    with pytest.raises(ValueError):
        source_recipe("https://example.com/beans", "<html>No structured recipe</html>")


@pytest.mark.parametrize("role", [None, "", "complete", "main", "side"])
def test_meal_role_extra(role):
    raw = raw_recipe(extras={"meal_planner_role": role})
    assert from_mealie(raw).meal_role == (role or None)


@pytest.mark.parametrize("role", ["mian", "MAIN", 1, ["main"]])
def test_invalid_meal_role_extra_is_rejected(role):
    with pytest.raises(ValueError, match="meal_planner_role"):
        from_mealie(raw_recipe(extras={"meal_planner_role": role}))


@pytest.mark.parametrize("duration, expected", [("P0DT0H25M0S", 25), ("P1DT2H3M", 1563)])
def test_source_day_durations(duration, expected):
    assert (
        source_recipe("https://example.com/beans", source_html(totalTime=duration)).total_minutes == expected
    )


def source_html(**changes):
    data = {
        "@type": "Recipe",
        "name": "Beans",
        "recipeYield": "4 servings",
        "totalTime": "PT25M",
        "image": "/beans.jpg",
        "recipeIngredient": ["2 cans beans"],
        "recipeInstructions": ["Heat beans"],
        **changes,
    }
    return '<script type="application/ld+json">' + json.dumps(data) + "</script>"


def test_source_uses_published_prep_and_cook_time():
    recipe = source_recipe(
        "https://example.com/beans", source_html(totalTime=None, prepTime="PT10M", cookTime="PT35M")
    )
    assert recipe.total_minutes == 45


def test_source_missing_time_remains_rejected():
    with pytest.raises(ValueError, match="no interpretable"):
        source_recipe("https://example.com/beans", source_html(totalTime=None))


@pytest.mark.parametrize("value", ["Serves: 4", "Servings 4", ["4", "4 servings"], 4])
def test_source_accepts_explicit_serving_counts(value):
    assert source_recipe("https://example.com/beans", source_html(recipeYield=value)).servings == 4


@pytest.mark.parametrize("value", ["4-6 servings", "12 cookies", ["4", "6"], [], None])
def test_source_never_guesses_ambiguous_servings(value):
    with pytest.raises(ValueError, match="servings"):
        source_recipe("https://example.com/beans", source_html(recipeYield=value))


def test_duplicate_json_ld_is_one_recipe_but_distinct_recipes_remain_rejected():
    html = source_html()
    assert source_recipe("https://example.com/beans", html + html).name == "Beans"
    with pytest.raises(ValueError, match="found 2"):
        source_recipe("https://example.com/beans", html + source_html(name="Rice"))


def test_saved_serving_label_and_day_duration():
    recipe = from_mealie(raw_recipe(recipeServings=0, recipeYield="Serves 4", totalTime="P0DT0H45M0S"))
    assert recipe.servings == 4 and recipe.total_minutes == 45
