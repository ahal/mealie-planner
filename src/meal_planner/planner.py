from __future__ import annotations

import logging
from datetime import date, timedelta

from pydantic import Field, ValidationError

from .api import identity
from .config import Settings, Slot, Strict, slots_for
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


class PlannedMeal(Strict):
    main: Recipe
    sides: list[Recipe] = Field(default_factory=list, max_length=2)

    def recipes(self):
        return [self.main, *self.sides]


def grouped(entries, slots):
    return {
        s.key: [
            e
            for e in entries
            if s in entry_slots(e, [s]) and (e.get("recipeId") or e.get("title") or e.get("text"))
        ]
        for s in slots
    }


def validate_meal(meal, slot):
    if any(not suitable_for_meal(r, slot.meal_type) for r in meal.recipes()):
        raise ValueError("recipe category is unsuitable for slot meal type")
    if meal.main.meal_role == "side" and slot.meal_type != "side":
        raise ValueError("side recipe cannot fill a main slot")
    if (meal.main.meal_role == "main") != bool(meal.sides):
        raise ValueError("mains need sides; complete meals must not have sides")
    if len(meal.sides) > 2 or any(r.meal_role != "side" for r in meal.sides):
        raise ValueError("proposal selected an invalid side")
    if any(
        near_duplicate(a.name, b.name) for i, a in enumerate(meal.recipes()) for b in meal.recipes()[i + 1 :]
    ) or len({r.key for r in meal.recipes()}) != len(meal.recipes()):
        raise ValueError("proposal contains duplicate components")


def validate_choices(proposal, slots, recipes, families, required_new):
    choices = proposal.meals
    if len(choices) != len(slots) or {c.slot for c in choices} != {s.key for s in slots}:
        raise ValueError("proposal must fill each target slot exactly once")
    lookup = {r.key: r for r in recipes}
    selected, used_families = {}, set()
    for choice in choices:
        if any(key not in lookup for key in [choice.recipe_key, *choice.side_keys]):
            raise ValueError("proposal selected an unknown or excluded recipe")
        recipe = lookup[choice.recipe_key]
        meal = PlannedMeal(main=recipe, sides=[lookup[key] for key in choice.side_keys])
        slot = next(s for s in slots if s.key == choice.slot)
        validate_meal(meal, slot)
        family = normalized(families[recipe.key])
        if family in used_families or any(
            recipe.key == r.key or near_duplicate(recipe.name, r.name)
            for r in (m.main for m in selected.values())
        ):
            raise ValueError("proposal contains duplicate or near-duplicate meals")
        selected[choice.slot] = meal
        used_families.add(family)
    if sum(r.is_new for r in (m.main for m in selected.values())) != required_new:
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

    def _history(self, slots, ignore_prefix=None):
        since = min(s.date for s in slots) - timedelta(days=self.settings.requirements.avoid_repeats_days)
        ids, names = set(), []
        if (
            "calendar" in self.settings.requirements.history_sources
            and self.settings.requirements.avoid_repeats_days
        ):
            for entry in self.mealie.plans(since, max(s.date for s in slots)):
                if ignore_prefix and (entry.get("text") or "").startswith(ignore_prefix):
                    continue
                if entry.get("recipeId"):
                    ids.add(entry["recipeId"])
                    raw = entry.get("recipe") or self.mealie.recipe(entry["recipeId"])
                    if raw.get("name"):
                        names.append(raw["name"])
        return since, ids, names

    def _matches(self, entry, recipe, slot):
        if not entry.get("recipeId"):
            return False
        if recipe.is_new:
            actual = from_mealie(self.mealie.recipe(entry["recipeId"]))
            if actual.source_url != recipe.source_url or actual.name != recipe.name:
                return False
        elif entry["recipeId"] != recipe.key:
            return False
        return float(entry.get("recipeScale", 1)) == slot.servings / recipe.servings

    def _run(self, slots, run_id, preview):
        settings = self.settings
        start, end = min(s.date for s in slots), max(s.date for s in slots)
        entries = self.mealie.plans(start, end)
        groups = grouped(entries, slots)
        current = occupied(entries, slots)
        prefix = "meal-planner:" + run_id + ":"
        open_slots = [s for s in slots if s.key not in current]
        cached = self.state.get("proposal:" + run_id)
        selected = {}
        if cached:
            # Persisted source data permits recovery after import/calendar write failures.
            selected = {
                key: PlannedMeal.model_validate(value if "main" in value else {"main": value})
                for key, value in cached.items()
            }
        elif open_slots:
            since, history_ids, history_names = self._history(slots)
            recipes = []
            for overview in self.mealie.recipes():
                if len(recipes) >= settings.runtime.max_candidates:
                    break
                try:
                    recipe = from_mealie(self.mealie.recipe(overview["id"]))
                except (ValueError, ValidationError, KeyError, TypeError) as exc:
                    log.info("skipped saved recipe %s: %s", overview["id"], exc)
                    continue
                if (
                    recipe.key in history_ids
                    or exclusion_reason(recipe, settings.requirements)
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
            for entry in entries:
                if entry.get("recipeId"):
                    history_names.append(self.mealie.recipe(entry["recipeId"])["name"])
            recipes = [r for r in recipes if not any(near_duplicate(r.name, n) for n in history_names)]
            # Present quicker dishes first while retaining slower fallback candidates.
            recipes.sort(key=lambda r: r.total_minutes)
            families = self.model.review(recipes, history_names)
            recipes = [r for r in recipes if r.key in families]

            def primary_candidate(recipe):
                return recipe.meal_role != "side" or any(s.meal_type == "side" for s in open_slots)

            required_new = min(settings.requirements.new_recipes_per_week, len(open_slots))
            required_new = max(required_new, len(open_slots) - sum(primary_candidate(r) for r in recipes))
            seen = []

            def needs_sides():
                return any(r.meal_role == "main" for r in recipes) and not any(
                    r.meal_role == "side" for r in recipes
                )

            if required_new or needs_sides():
                while len(seen) < settings.runtime.max_discovery_urls:
                    new_mains = sum(r.is_new and primary_candidate(r) for r in recipes)
                    if new_mains >= required_new and needs_sides():
                        urls = self.model.discover(3, history_names, seen, sides=True)
                    else:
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
                            reason = exclusion_reason(recipe, settings.requirements)
                            if not any(suitable_for_meal(recipe, s.meal_type) for s in open_slots):
                                reason = reason or "unsuitable meal type"
                            if any(near_duplicate(recipe.name, n) for n in history_names):
                                reason = reason or "similar to a recent meal"
                            if any(
                                r.source_url.rstrip("/") == recipe.source_url.rstrip("/") for r in recipes
                            ):
                                reason = reason or "duplicate source URL"
                            if reason:
                                log.info("skipped source %s: %s", url, reason)
                            else:
                                new.append(recipe)
                        except TimeoutError:
                            raise
                        except (ValueError, KeyError, TypeError, OSError) as exc:
                            log.info("skipped source %s: %s: %s", url, type(exc).__name__, exc)
                        except Exception as exc:
                            # Network/source failures consume a URL attempt, not a calendar slot.
                            log.info("source unavailable %s: %s: %s", url, type(exc).__name__, exc)
                    families.update(self.model.review(new, history_names))
                    recipes.extend(r for r in new if r.key in families)
                    if (
                        sum(r.is_new and primary_candidate(r) for r in recipes) >= required_new
                        and not needs_sides()
                    ):
                        break
            mains = [r for r in recipes if primary_candidate(r)]
            available_new = sum(r.is_new for r in mains)
            if available_new < required_new:
                log.warning(
                    "discovery tried %s URLs and found %s new mains (wanted %s); "
                    "filling remaining slots from saved recipes where possible",
                    len(seen),
                    available_new,
                    required_new,
                )
                required_new = available_new
            if len(mains) < len(open_slots):
                raise ValueError(
                    f"not enough eligible recipes: {len(mains)} mains for {len(open_slots)} slots "
                    f"after trying {len(seen)} source URLs; ingredient and history constraints were not relaxed"
                )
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

        # Resume missing companions only while every existing component is still ours.
        target_slots = list(open_slots)
        if cached:
            for slot in slots:
                if slot.key not in current or slot.key not in selected:
                    continue
                meal = selected[slot.key]
                marker = prefix + slot.key
                expected = {marker: meal.main} | {marker + f":side:{i}": r for i, r in enumerate(meal.sides)}
                present = {e.get("text"): e for e in groups[slot.key]}
                if marker not in present or any(
                    e.get("text") not in expected
                    or e.get("title")
                    or e.get("endDate") not in (None, e["date"])
                    or not self._matches(e, expected[e["text"]], slot)
                    for e in groups[slot.key]
                ):
                    continue
                if any(
                    key not in present and (self.state.get("effect:" + key) or {}).get("status") != "done"
                    for key in expected
                    if key != marker
                ):
                    target_slots.append(slot)

        # Revalidate every unwritten component, including companions on partially saved meals.
        if selected and target_slots:
            since, history_ids, history_names = self._history(slots, ignore_prefix=prefix)
            remaining = {}
            for slot in target_slots:
                if slot.key not in selected:
                    raise ValueError("calendar changed since proposal; target slot has no persisted choice")
                meal = selected[slot.key]
                refreshed = []
                for recipe in meal.recipes():
                    recipe = remaining.get(recipe.key, recipe)
                    if recipe.key not in remaining and not recipe.is_new:
                        actual_recipe = from_mealie(self.mealie.recipe(recipe.key))
                        actual_recipe.meal_role = actual_recipe.meal_role or recipe.meal_role
                        recipe = actual_recipe
                    if (
                        exclusion_reason(recipe, settings.requirements)
                        or not suitable_for_meal(recipe, slot.meal_type)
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
                    refreshed.append(recipe)
                    remaining[recipe.key] = recipe
                selected[slot.key] = PlannedMeal(main=refreshed[0], sides=refreshed[1:])
            if cached:
                reviewed = self.model.review(list(remaining.values()), history_names)
                if set(reviewed) != set(remaining):
                    raise ValueError("resumed proposal failed current ingredient review")
                main_families = [normalized(reviewed[selected[s.key].main.key]) for s in target_slots]
                if len(set(main_families)) != len(main_families):
                    raise ValueError("resumed proposal contains duplicate dish families")
            for slot in target_slots:
                validate_meal(selected[slot.key], slot)

        result = {"run_id": run_id, "preview": preview, "meals": [], "shopping_list_id": None}
        if preview:
            preview_meals = []
            for slot in slots:
                components = []
                for entry in groups[slot.key]:
                    if entry.get("recipeId"):
                        r = from_mealie(self.mealie.recipe(entry["recipeId"]))
                        components.append((r, float(entry.get("recipeScale", 1)) * r.servings, True))
                if slot in target_slots and slot.key in selected:
                    marker = prefix + slot.key
                    present = {e.get("text") for e in groups[slot.key]}
                    for index, r in enumerate(selected[slot.key].recipes()):
                        component_marker = marker if index == 0 else marker + f":side:{index - 1}"
                        if (
                            component_marker not in present
                            and (self.state.get("effect:" + component_marker) or {}).get("status") != "done"
                        ):
                            components.append((r, slot.servings, False))
                for index, (r, servings, preserved) in enumerate(components):
                    result["meals"].append(
                        {
                            "slot": slot.key,
                            "name": r.name,
                            "servings": servings,
                            "source_url": r.source_url,
                            "preserved": preserved,
                            "role": "main" if index == 0 else "side",
                        }
                    )
                    preview_meals.append((r, servings))
            result["shopping"] = shopping_lines(preview_meals) if settings.shopping.enabled else []
            return result

        for slot in target_slots:
            meal = selected[slot.key]
            marker = prefix + slot.key
            main_entry = None
            for index, recipe in enumerate(meal.recipes()):
                component_marker = marker if index == 0 else marker + f":side:{index - 1}"
                role = recipe.meal_role
                if recipe.is_new:
                    recipe = self.mealie.import_recipe(recipe)
                    if (
                        exclusion_reason(recipe, settings.requirements)
                        or not suitable_for_meal(recipe, slot.meal_type)
                        or recipe.total_minutes != meal.recipes()[index].total_minutes
                    ):
                        raise ValueError("imported recipe failed ingredient or meal-type validation")
                recipe.meal_role = role
                self.mealie.remember_meal_role(recipe)
                if index == 0:
                    main_entry = self.mealie.save_meal(slot, recipe, component_marker)
                    if (
                        not main_entry
                        or main_entry.get("text") != marker
                        or main_entry.get("recipeId") != recipe.key
                        or float(main_entry.get("recipeScale", 1)) != slot.servings / recipe.servings
                        or main_entry.get("title")
                    ):
                        break
                else:
                    self.mealie.save_meal(slot, recipe, component_marker, companion_of=main_entry)

        actual_entries = self.mealie.plans(start, end)
        actual = occupied(actual_entries, slots)
        missing = [s.key for s in slots if s.key not in actual]
        if missing:
            raise RuntimeError("calendar readback missing slots: " + ", ".join(missing))
        grocery_meals = []
        for slot in slots:
            for entry in grouped(actual_entries, [slot])[slot.key]:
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
