from __future__ import annotations

import logging
from datetime import date, timedelta

from pydantic import ValidationError

from .api import identity
from .config import Settings, Slot, slots_for
from .recipes import (
    Recipe,
    exclusion_reason,
    from_mealie,
    near_duplicate,
    normalized,
    shopping_lines,
    suitable_for_meal,
)
from .sources import fetch_public, source_recipe

log = logging.getLogger(__name__)


def entry_slots(entry: dict, slots: list[Slot]) -> list[Slot]:
    start = date.fromisoformat(entry["date"][:10])
    end = date.fromisoformat((entry.get("endDate") or entry["date"])[:10])
    return [s for s in slots if start <= s.date <= end and s.meal_type == entry.get("entryType")]


def occupied(entries, slots):
    return {
        slot.key: p
        for p in entries
        if p.get("recipeId") or p.get("title") or p.get("text")
        for slot in entry_slots(p, slots)
    }


def validate_choices(proposal, slots, recipes, families, required_new):
    choices = proposal.meals
    if len(choices) != len(slots) or {c.slot for c in choices} != {s.key for s in slots}:
        raise ValueError("proposal must fill each target slot exactly once")
    lookup = {r.key: r for r in recipes}
    selected, used_families = {}, set()
    for choice in choices:
        if choice.recipe_key not in lookup:
            raise ValueError("proposal selected an unknown or excluded recipe")
        recipe = lookup[choice.recipe_key]
        slot = next(s for s in slots if s.key == choice.slot)
        if not suitable_for_meal(recipe, slot.meal_type):
            raise ValueError("recipe category is unsuitable for slot meal type")
        family = normalized(families[recipe.key])
        if recipe.total_minutes > slot.max_total_minutes:
            raise ValueError("proposal exceeded slot cooking-time limit")
        if family in used_families or any(
            recipe.key == r.key or near_duplicate(recipe.name, r.name) for r in selected.values()
        ):
            raise ValueError("proposal contains duplicate or near-duplicate meals")
        selected[choice.slot] = recipe
        used_families.add(family)
    if sum(r.is_new for r in selected.values()) != required_new:
        raise ValueError("proposal did not honor new-recipe count")
    return selected


class Planner:
    def __init__(self, settings: Settings, state, mealie, model):
        self.settings, self.state, self.mealie, self.model = settings, state, mealie, model

    def run(self, reference: date, preview: bool = False):
        slots = slots_for(self.settings, reference)
        run_id = identity([self.settings.mealie.url.rstrip("/"), [s.key for s in slots]])
        with self.state.lock():
            if not preview:
                self.state.event(run_id, "running")
            try:
                result = self._run(slots, run_id, preview)
                if not preview:
                    self.state.event(run_id, "complete", usage=self.model.usage, result=result)
                return result
            except Exception as exc:
                if not preview:
                    self.state.event(run_id, "failed", error=str(exc), usage=self.model.usage)
                raise

    def _history(self, slots):
        since = min(s.date for s in slots) - timedelta(days=self.settings.requirements.avoid_repeats_days)
        ids, names = set(), []
        if (
            "calendar" in self.settings.requirements.history_sources
            and self.settings.requirements.avoid_repeats_days
        ):
            for entry in self.mealie.plans(since, max(s.date for s in slots)):
                if entry.get("recipeId"):
                    ids.add(entry["recipeId"])
                    raw = entry.get("recipe") or self.mealie.recipe(entry["recipeId"])
                    if raw.get("name"):
                        names.append(raw["name"])
        return since, ids, names

    def _run(self, slots, run_id, preview):
        settings = self.settings
        start, end = min(s.date for s in slots), max(s.date for s in slots)
        current = occupied(self.mealie.plans(start, end), slots)
        open_slots = [s for s in slots if s.key not in current]
        cached = self.state.get("proposal:" + run_id)
        selected = {}
        if cached:
            # Persisted source data permits recovery after import/calendar write failures.
            selected = {key: Recipe.model_validate(value) for key, value in cached.items()}
        elif open_slots:
            since, history_ids, history_names = self._history(slots)
            recipes = []
            for overview in self.mealie.recipes():
                if len(recipes) >= settings.runtime.max_candidates:
                    break
                try:
                    recipe = from_mealie(self.mealie.recipe(overview["id"]))
                except (ValueError, ValidationError, KeyError, TypeError):
                    continue
                if (
                    recipe.key in history_ids
                    or exclusion_reason(recipe, settings.requirements)
                    or recipe.total_minutes > max(s.max_total_minutes for s in open_slots)
                    or not any(suitable_for_meal(recipe, s.meal_type) for s in open_slots)
                ):
                    continue
                if (
                    "last_made" in settings.requirements.history_sources
                    and recipe.last_made
                    and settings.requirements.avoid_repeats_days
                    and recipe.last_made >= since
                ):
                    history_names.append(recipe.name)
                    continue
                recipes.append(recipe)
            # Occupied meals also constrain variety even when calendar history is disabled.
            for entry in current.values():
                if entry.get("recipeId"):
                    history_names.append(self.mealie.recipe(entry["recipeId"])["name"])
            recipes = [r for r in recipes if not any(near_duplicate(r.name, n) for n in history_names)]
            families = self.model.review(recipes, history_names)
            recipes = [r for r in recipes if r.key in families]
            required_new = min(settings.requirements.new_recipes_per_week, len(open_slots))
            required_new = max(required_new, len(open_slots) - len(recipes))
            seen = []
            if required_new:
                while len(seen) < settings.runtime.max_discovery_urls:
                    urls = self.model.discover(max(required_new * 2, 3), history_names, seen)
                    fresh = [u for u in dict.fromkeys(urls) if u not in seen]
                    if not fresh:
                        break
                    new = []
                    for url in fresh[: settings.runtime.max_discovery_urls - len(seen)]:
                        seen.append(url)
                        try:
                            recipe = source_recipe(
                                url, fetch_public(url, settings.runtime.request_timeout_seconds)
                            )
                            if (
                                not exclusion_reason(recipe, settings.requirements)
                                and any(suitable_for_meal(recipe, s.meal_type) for s in open_slots)
                                and recipe.total_minutes <= max(s.max_total_minutes for s in open_slots)
                                and not any(near_duplicate(recipe.name, n) for n in history_names)
                                and not any(
                                    r.source_url.rstrip("/") == recipe.source_url.rstrip("/") for r in recipes
                                )
                            ):
                                new.append(recipe)
                        except TimeoutError:
                            raise
                        except (ValueError, KeyError, TypeError, OSError) as exc:
                            log.info("skipped source: %s", type(exc).__name__)
                        except Exception as exc:
                            # Network/source failures consume a URL attempt, not a calendar slot.
                            log.info("source unavailable: %s", type(exc).__name__)
                    families.update(self.model.review(new, history_names))
                    recipes.extend(r for r in new if r.key in families)
                    if sum(r.is_new for r in recipes) >= required_new:
                        break
            if len(recipes) < len(open_slots) or sum(r.is_new for r in recipes) < required_new:
                raise ValueError("not enough eligible recipes; constraints were not relaxed")
            error = None
            for _ in range(2):
                try:
                    proposal = self.model.choose(open_slots, recipes, families, history_names, required_new)
                    selected = validate_choices(proposal, open_slots, recipes, families, required_new)
                    break
                except (ValueError, ValidationError) as exc:
                    error = exc
            if not selected:
                raise ValueError(f"no valid complete proposal: {error}")
            if not preview:
                self.state.set(
                    "proposal:" + run_id, {k: r.model_dump(mode="json") for k, r in selected.items()}
                )

        # Cached proposals are revalidated against changed configuration, recipe content and history.
        if selected:
            since, history_ids, history_names = self._history(slots)
            for slot in open_slots:
                if slot.key not in selected:
                    # A human removed a previously occupied meal. A fresh future run can plan it;
                    # do not silently expand an already approved/persisted proposal.
                    raise ValueError("calendar changed since proposal; target slot has no persisted choice")
                recipe = selected[slot.key]
                if not recipe.is_new:
                    recipe = from_mealie(self.mealie.recipe(recipe.key))
                    selected[slot.key] = recipe
                if (
                    exclusion_reason(recipe, settings.requirements)
                    or not suitable_for_meal(recipe, slot.meal_type)
                    or recipe.total_minutes > slot.max_total_minutes
                    or recipe.key in history_ids
                    or any(near_duplicate(recipe.name, n) for n in history_names)
                    or (
                        "last_made" in settings.requirements.history_sources
                        and recipe.last_made
                        and settings.requirements.avoid_repeats_days
                        and recipe.last_made >= since
                    )
                ):
                    raise ValueError("persisted proposal no longer satisfies requirements")
            if cached and open_slots:
                remaining = [selected[s.key] for s in open_slots]
                reviewed = self.model.review(remaining, history_names)
                if set(reviewed) != {r.key for r in remaining}:
                    raise ValueError("resumed proposal failed current ingredient review")
                if len({normalized(family) for family in reviewed.values()}) != len(remaining):
                    raise ValueError("resumed proposal contains duplicate dish families")

        result = {"run_id": run_id, "preview": preview, "meals": [], "shopping_list_id": None}
        if preview:
            preview_meals = []
            for slot in slots:
                entry = current.get(slot.key)
                if entry and entry.get("recipeId"):
                    r = from_mealie(self.mealie.recipe(entry["recipeId"]))
                    servings = float(entry.get("recipeScale", 1)) * r.servings
                elif slot.key in selected:
                    r, servings = selected[slot.key], slot.servings
                else:
                    continue
                result["meals"].append(
                    {
                        "slot": slot.key,
                        "name": r.name,
                        "servings": servings,
                        "source_url": r.source_url,
                        "preserved": bool(entry),
                    }
                )
                preview_meals.append((r, servings))
            result["shopping"] = shopping_lines(preview_meals) if settings.shopping.enabled else []
            return result

        for slot in open_slots:
            recipe = selected[slot.key]
            if recipe.is_new:
                recipe = self.mealie.import_recipe(recipe)
                if exclusion_reason(recipe, settings.requirements) or not suitable_for_meal(
                    recipe, slot.meal_type
                ):
                    raise ValueError("imported recipe failed ingredient or meal-type validation")
            self.mealie.save_meal(slot, recipe, "meal-planner:" + run_id + ":" + slot.key)

        actual = occupied(self.mealie.plans(start, end), slots)
        missing = [s.key for s in slots if s.key not in actual]
        if missing:
            raise RuntimeError("calendar readback missing slots: " + ", ".join(missing))
        grocery_meals = []
        for slot in slots:
            entry = actual[slot.key]
            result["meals"].append(
                {"slot": slot.key, "recipe_id": entry.get("recipeId"), "preserved": slot.key in current}
            )
            if entry.get("recipeId"):
                r = from_mealie(self.mealie.recipe(entry["recipeId"]))
                grocery_meals.append((r, r.servings * float(entry.get("recipeScale", 1))))
        if settings.shopping.enabled:
            name = settings.shopping.list_name
            if settings.shopping.separate_list_per_week:
                name += " — " + str(start)
            list_marker = "list:" + (
                run_id if settings.shopping.separate_list_per_week else identity([settings.mealie.url, name])
            )
            saved_list = self.mealie.list_for(name, list_marker)
            if not saved_list:
                raise RuntimeError("planner shopping list was removed manually")
            result["shopping_list_id"] = saved_list["id"]
            # Freeze contributions before the first write. Later manual meal replacements
            # must not cause an automatic reconciliation or add a second set of groceries.
            lines = self.state.get("groceries:" + run_id)
            if lines is None:
                lines = shopping_lines(grocery_meals)
                self.state.set("groceries:" + run_id, lines)
            for index, line in enumerate(lines):
                self.mealie.save_line(saved_list["id"], line, f"grocery:{run_id}:{index}")
        return result
