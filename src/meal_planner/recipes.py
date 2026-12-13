from __future__ import annotations

import json
import re
import unicodedata
from datetime import date
from decimal import Decimal
from difflib import SequenceMatcher
from fractions import Fraction
from typing import Literal

from pydantic import Field

from .config import Requirements, Strict

MEAL_ROLE_KEY = "meal_planner_role"
MEAL_ROLES = {"complete", "main", "side"}


SHELLFISH = [
    "shellfish",
    "shrimp",
    "prawn",
    "crab",
    "lobster",
    "crayfish",
    "crawfish",
    "langoustine",
    "scampi",
    "krill",
    "barnacle",
    "clam",
    "mussel",
    "oyster",
    "scallop",
    "cockle",
    "whelk",
    "abalone",
    "conch",
    "periwinkle",
    "squid",
    "octopus",
    "cuttlefish",
    "calamari",
    "escargot",
    "snail",
    "belacan",
    "terasi",
    "bagoong",
    "ebi",
    "katsu ebi",
    "camarón",
    "camarones",
]


def normalized(text: str) -> str:
    return re.sub(
        r"[^a-z0-9]+", " ", unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode().lower()
    ).strip()


def contains(text: str, term: str) -> bool:
    term = normalized(term)
    return bool(term and re.search(r"\b" + re.escape(term) + r"(?:s|es)?\b", normalized(text)))


def near_duplicate(a: str, b: str) -> bool:
    stop = {"easy", "quick", "best", "simple", "the", "recipe", "minute", "minutes"}

    def tokens(s):
        return {x for x in normalized(s).split() if x not in stop and not x.isdigit()}

    aa, bb = tokens(a), tokens(b)
    if not aa or not bb:
        return False
    return (
        aa <= bb
        or bb <= aa
        or len(aa & bb) / len(aa | bb) >= 0.65
        or SequenceMatcher(None, " ".join(sorted(aa)), " ".join(sorted(bb))).ratio() >= 0.9
    )


def minutes(value) -> float | None:
    if not value:
        return None
    text = str(value).strip().lower()
    iso = re.fullmatch(
        r"p(?:(\d+(?:\.\d+)?)d)?(?:t(?:(\d+(?:\.\d+)?)h)?"
        r"(?:(\d+(?:\.\d+)?)m)?(?:(\d+(?:\.\d+)?)s)?)?",
        text,
    )
    if iso and any(iso.groups()):
        d, h, m, s = (float(x or 0) for x in iso.groups())
        return d * 1440 + h * 60 + m + s / 60
    matches = re.findall(r"(\d+(?:\.\d+)?)\s*(hours?|hrs?|h|minutes?|mins?|m)\b", text)
    if matches:
        return sum(float(n) * (60 if unit.startswith("h") else 1) for n, unit in matches)
    return None


def servings(value) -> float:
    """Accept explicit serving counts, never infer servings from a yield in cups/pieces."""
    if isinstance(value, list):
        counts = {servings(item) for item in value}
        if len(counts) != 1:
            raise ValueError("source servings are ambiguous")
        return counts.pop()
    text = str(value or "").strip()
    match = re.fullmatch(
        r"(?:(?:serves|servings?|yield)\s*:?\s*)?(\d+(?:\.\d+)?)"
        r"\s*(?:servings?|people|portions?)?",
        text,
        re.I,
    )
    if not match or float(match[1]) <= 0:
        raise ValueError("source servings are ambiguous or missing")
    return float(match[1])


class Recipe(Strict):
    key: str
    name: str
    slug: str = ""
    source_url: str = ""
    image: str = ""
    servings: float = Field(gt=0)
    total_minutes: float = Field(gt=0)
    ingredients: list[dict]
    instructions: list[str]
    categories: list[str] = Field(default_factory=list)
    meal_role: Literal["complete", "main", "side"] | None = None
    last_made: date | None = None
    schema_data: dict | None = None

    @property
    def is_new(self):
        return self.key.startswith("url:")

    def ingredient_texts(self) -> list[str]:
        return [
            str(
                i.get("display")
                or i.get("originalText")
                or i.get("note")
                or (i.get("food") or {}).get("name")
                or ""
            ).strip()
            for i in self.ingredients
        ]


def from_mealie(raw: dict) -> Recipe:
    total = raw.get("totalTimeSeconds")
    total = float(total) / 60 if total else minutes(raw.get("totalTime"))
    if not total:
        prep = raw.get("prepTimeSeconds") or (minutes(raw.get("prepTime")) or 0) * 60
        cook = raw.get("performTimeSeconds") or (minutes(raw.get("performTime")) or 0) * 60
        total = (prep + cook) / 60
    serving_count = servings(
        raw.get("recipeServings") or raw.get("recipeYieldQuantity") or raw.get("recipeYield")
    )
    made = raw.get("lastMade")
    role = (raw.get("extras") or {}).get(MEAL_ROLE_KEY)
    if role is not None and role != "" and (not isinstance(role, str) or role not in MEAL_ROLES):
        raise ValueError(f"invalid {MEAL_ROLE_KEY}; expected complete, main or side")
    return Recipe(
        key=str(raw["id"]),
        slug=raw.get("slug", ""),
        name=raw["name"],
        source_url=raw.get("orgURL") or "",
        image=str(raw.get("image") or ""),
        servings=serving_count,
        total_minutes=total or 0,
        ingredients=raw.get("recipeIngredient") or [],
        instructions=[i["text"] for i in raw.get("recipeInstructions", []) if i.get("text")],
        categories=[c["name"] for c in raw.get("recipeCategory") or [] if c.get("name")],
        last_made=date.fromisoformat(made[:10]) if made else None,
        meal_role=role or None,
    )


def suitable_for_meal(recipe: Recipe, meal_type: str) -> bool:
    if meal_type == "dinner":
        return not any(
            contains(category, term) for category in recipe.categories for term in ("breakfast", "brunch")
        )
    return True


def exclusion_reason(recipe: Recipe, requirements: Requirements) -> str | None:
    if recipe.key in requirements.excluded_recipe_ids:
        return "explicitly excluded recipe"
    if not recipe.instructions or not recipe.ingredients or any(not s for s in recipe.ingredient_texts()):
        return "missing instructions or ingredients"
    exclusions = list(requirements.excluded_ingredients)
    if any(normalized(s) == "shellfish" for s in exclusions):
        exclusions.extend(SHELLFISH)
    for term in requirements.excluded_ingredients:
        exclusions.extend(requirements.ingredient_aliases.get(term, []))
    text = " ".join([recipe.name, json.dumps(recipe.ingredients, ensure_ascii=False), *recipe.instructions])
    if any(contains(text, term) for term in exclusions):
        return "excluded ingredient"
    if requirements.excluded_ingredients and any(
        contains(text, term) for term in requirements.ambiguous_ingredients
    ):
        return "ambiguous ingredient composition"
    if any(i.get("referencedRecipe") for i in recipe.ingredients):
        return "unresolved component recipe"
    return None


_NUMBER = r"(?:\d+\s+\d+/\d+|\d+/\d+|\d+(?:\.\d+)?)"
_AMOUNT = re.compile(rf"^(?P<low>{_NUMBER})(?:\s*(?:to|[-–—])\s*(?P<high>{_NUMBER}))?\s+(?P<text>.+)$")
_UNITS = {
    "tablespoon": "tbsp",
    "tablespoons": "tbsp",
    "tbsp": "tbsp",
    "tbsps": "tbsp",
    "teaspoon": "tsp",
    "teaspoons": "tsp",
    "tsp": "tsp",
    "tsps": "tsp",
    "cup": "cups",
    "cups": "cups",
    "ounce": "oz",
    "ounces": "oz",
    "oz": "oz",
    "pound": "lb",
    "pounds": "lb",
    "lb": "lb",
    "lbs": "lb",
}


def _fraction(text: str) -> Fraction:
    return sum((Fraction(part) for part in text.split()), Fraction())


def _amount_text(amount: Fraction) -> str:
    if amount.denominator == 1:
        return str(amount.numerator)
    if amount.denominator <= 16:
        whole, remainder = divmod(amount.numerator, amount.denominator)
        return f"{whole} {remainder}/{amount.denominator}" if whole else str(amount)
    return f"{float(amount):.3f}".rstrip("0").rstrip(".")


def _text_ingredient(text: str, scale: Fraction) -> tuple[Fraction | None, str]:
    # NFKC alone turns 1½ into 11/2. Separate vulgar fractions first.
    expanded = "".join(
        " " + unicodedata.normalize("NFKC", c) if "VULGAR FRACTION" in unicodedata.name(c, "") else c
        for c in text
    ).replace("⁄", "/")
    expanded = " ".join(expanded.split())
    match = _AMOUNT.fullmatch(expanded)
    if not match:
        # Ingredients without an amount (e.g. salt to taste) need no scaling.
        if re.match(r"\d", expanded) and scale != 1:
            return None, f"{text} (review quantity: ×{_amount_text(scale)})"
        return None, text
    try:
        low = _fraction(match["low"]) * scale
        high = _fraction(match["high"]) * scale if match["high"] else None
    except (ValueError, ZeroDivisionError):
        return None, f"{text} (review quantity: ×{_amount_text(scale)})"
    rest = match["text"]
    unit, separator, food = rest.partition(" ")
    if unit.lower().rstrip(".") in _UNITS:
        rest = _UNITS[unit.lower().rstrip(".")] + separator + food
    if high is not None:
        return None, f"{_amount_text(low)}–{_amount_text(high)} {rest}"
    return low, rest


def shopping_lines(meals: list[tuple[Recipe, float]]) -> list[dict]:
    """Scale text quantities; merge exact food/unit IDs or matching text, without conversions."""
    totals: dict[tuple, dict] = {}
    text_totals: dict[tuple, dict] = {}
    for recipe, servings in meals:
        scale = Decimal(str(servings)) / Decimal(str(recipe.servings))
        text_scale = (Fraction(str(servings)) / Fraction(str(recipe.servings))).limit_denominator(1000000)
        for index, ingredient in enumerate(recipe.ingredients):
            food, unit = ingredient.get("food") or {}, ingredient.get("unit") or {}
            qty = ingredient.get("quantity")
            if food.get("id") and qty is not None and Decimal(str(qty)) > 0:
                key = (food["id"], unit.get("id"), ingredient.get("note") or "")
                if key not in totals:
                    totals[key] = {
                        "quantity": Decimal(0),
                        "foodId": food["id"],
                        "unitId": unit.get("id"),
                        "note": ingredient.get("note") or "",
                        "food_name": food.get("name", ""),
                        "unit_name": unit.get("name", ""),
                    }
                totals[key]["quantity"] += Decimal(str(qty)) * scale
            else:
                text = recipe.ingredient_texts()[index]
                quantity, note = _text_ingredient(text, text_scale)
                # Keep punctuation and preparation details distinct. Do not guess food identities.
                key = (note.casefold(), quantity is None)
                if quantity is None and re.match(r"\d", note):
                    key += (len(text_totals),)
                if key not in text_totals:
                    text_totals[key] = {"quantity": Fraction(), "note": note}
                if quantity is not None:
                    text_totals[key]["quantity"] += quantity
    return [
        dict(v, quantity=float(v["quantity"])) for _, v in sorted(totals.items(), key=lambda x: str(x[0]))
    ] + [dict(v, quantity=float(v["quantity"])) for v in text_totals.values()]
