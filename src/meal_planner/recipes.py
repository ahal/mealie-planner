from __future__ import annotations

import json
import re
import unicodedata
from datetime import date
from decimal import Decimal
from difflib import SequenceMatcher

from pydantic import Field

from .config import Requirements, Strict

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
    iso = re.fullmatch(r"pt(?:(\d+(?:\.\d+)?)h)?(?:(\d+(?:\.\d+)?)m)?(?:(\d+(?:\.\d+)?)s)?", text)
    if iso and any(iso.groups()):
        h, m, s = (float(x or 0) for x in iso.groups())
        return h * 60 + m + s / 60
    matches = re.findall(r"(\d+(?:\.\d+)?)\s*(hours?|hrs?|h|minutes?|mins?|m)\b", text)
    if matches:
        return sum(float(n) * (60 if unit.startswith("h") else 1) for n, unit in matches)
    return None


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
    servings = raw.get("recipeServings") or raw.get("recipeYieldQuantity")
    if not servings:
        m = re.fullmatch(
            r"\s*(\d+(?:\.\d+)?)\s*(?:servings?|people|portions?)?\s*",
            str(raw.get("recipeYield") or ""),
            re.I,
        )
        servings = float(m[1]) if m else 0
    made = raw.get("lastMade")
    return Recipe(
        key=str(raw["id"]),
        slug=raw.get("slug", ""),
        name=raw["name"],
        source_url=raw.get("orgURL") or "",
        image=str(raw.get("image") or ""),
        servings=servings or 0,
        total_minutes=total or 0,
        ingredients=raw.get("recipeIngredient") or [],
        instructions=[i["text"] for i in raw.get("recipeInstructions", []) if i.get("text")],
        last_made=date.fromisoformat(made[:10]) if made else None,
    )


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


def shopping_lines(meals: list[tuple[Recipe, float]]) -> list[dict]:
    """Aggregate only exact Mealie food/unit identities; never infer unit conversions."""
    totals: dict[tuple, dict] = {}
    unresolved = []
    for recipe, servings in meals:
        scale = Decimal(str(servings)) / Decimal(str(recipe.servings))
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
                unresolved.append(
                    {
                        "quantity": 1,
                        "note": f"REVIEW: {text} — {recipe.name}; "
                        f"multiply source quantities by {scale.normalize()} for {servings:g} servings",
                    }
                )
    return [
        dict(v, quantity=float(v["quantity"])) for _, v in sorted(totals.items(), key=lambda x: str(x[0]))
    ] + unresolved
