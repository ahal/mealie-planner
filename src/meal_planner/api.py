from __future__ import annotations

import hashlib
import json
import logging
import time
from urllib.parse import quote

import httpx

from .config import Settings
from .recipes import MEAL_ROLE_KEY, Recipe, from_mealie
from .sources import fetch_public
from .state import State

log = logging.getLogger(__name__)


class APIError(RuntimeError):
    def __init__(self, method, path, status):
        self.status = status
        super().__init__(f"Mealie {method} {path.split('?')[0]} failed: HTTP {status}")


class Mealie:
    def __init__(self, settings: Settings, state: State, client: httpx.Client | None = None):
        self.settings, self.state = settings, state
        self.client = client or httpx.Client(
            base_url=settings.mealie.url.rstrip("/") + "/",
            headers={"Authorization": "Bearer " + settings.mealie.secret()},
            timeout=settings.runtime.request_timeout_seconds,
        )

    def close(self):
        self.client.close()

    def request(self, method: str, path: str, **kwargs):
        # Only reads may be retried blindly. Mutations use write-ahead intents and readback.
        attempts = self.settings.runtime.read_retries + 1 if method == "GET" else 1
        for attempt in range(attempts):
            try:
                response = self.client.request(method, path.lstrip("/"), **kwargs)
                if response.status_code == 429 or response.status_code >= 500:
                    if attempt + 1 < attempts:
                        time.sleep(min(2**attempt, 8))
                        continue
                if response.is_error:
                    raise APIError(method, path, response.status_code)
                return response.json() if response.content else None
            except httpx.TransportError:
                if attempt + 1 == attempts:
                    raise RuntimeError(f"Mealie {method} {path.split('?')[0]} transport failure") from None
                time.sleep(min(2**attempt, 8))

    def pages(self, path: str, **params):
        page = 1
        while True:
            data = self.request("GET", path, params={**params, "page": page, "perPage": 100})
            if isinstance(data, list):
                yield from data
                return
            items = data.get("items", [])
            yield from items
            if len(items) < 100 or page * 100 >= data.get("total", float("inf")):
                return
            page += 1

    def recipes(self):
        return list(self.pages("/api/recipes"))

    def recipe(self, key: str):
        raw = self.request("GET", "/api/recipes/" + quote(key, safe=""))
        # Mealie 3.32 keeps cooking dates on household metadata, not RecipeOut.
        if (
            "last_made" in self.settings.requirements.history_sources
            and self.settings.requirements.avoid_repeats_days
        ):
            meta = self.request("GET", "/api/households/self/recipes/" + quote(raw["slug"], safe=""))
            raw["lastMade"] = meta.get("lastMade")
        return raw

    def plans(self, start, end):
        return list(self.pages("/api/households/mealplans", start_date=str(start), end_date=str(end)))

    def write_once(self, key: str, find, create):
        existing = find()
        if existing:
            self.state.set("effect:" + key, {"status": "done", "id": str(existing["id"])})
            return existing
        intent = self.state.get("effect:" + key)
        if intent:
            # A missing acknowledged item may have been removed manually. Never recreate it.
            if intent["status"] == "done":
                return None
            raise RuntimeError(f"unresolved write {key}; inspect Mealie and status before recovery")
        self.state.set("effect:" + key, {"status": "pending"})
        try:
            create()
        except TimeoutError:
            raise
        except Exception:
            existing = find()
            if not existing:
                raise
        existing = find()
        if not existing:
            raise RuntimeError(f"write {key} not confirmed by readback; will not blindly repeat it")
        self.state.set("effect:" + key, {"status": "done", "id": str(existing["id"])})
        return existing

    def remember_meal_role(self, recipe: Recipe):
        """Fill missing metadata only; existing classifications (including manual edits) win."""
        if recipe.meal_role is None:
            return
        raw = self.recipe(recipe.key)
        current = from_mealie(raw)
        if current.meal_role is not None:
            if current.meal_role != recipe.meal_role:
                raise ValueError("recipe classification changed since proposal")
            return
        extras = {**(raw.get("extras") or {}), MEAL_ROLE_KEY: recipe.meal_role}
        path = "/api/recipes/" + quote(raw["slug"], safe="")
        try:
            self.request("PATCH", path, json={"extras": extras})
        except TimeoutError:
            raise
        except RuntimeError:
            # PATCH is idempotent, but confirm an ambiguous response instead of retrying.
            if from_mealie(self.recipe(recipe.key)).meal_role != recipe.meal_role:
                raise
        if from_mealie(self.recipe(recipe.key)).meal_role != recipe.meal_role:
            raise RuntimeError("recipe classification metadata was not confirmed by readback")

    def save_meal(self, slot, recipe: Recipe, marker: str, *, companion_of=None):
        def find():
            entries = [
                p
                for p in self.plans(slot.date, slot.date)
                if p.get("entryType") == slot.meal_type
                and (p.get("recipeId") or p.get("title") or p.get("text"))
            ]
            existing = next((p for p in entries if p.get("text") == marker), None)
            if existing:
                return existing
            if companion_of is None:
                return next(iter(entries), None)
            # A companion is authorized only while its original main is still unchanged.
            parent_marker = companion_of["text"]
            if companion_of not in entries or any(
                p.get("text") != parent_marker
                and not (p.get("text") or "").startswith(parent_marker + ":side:")
                for p in entries
            ):
                raise RuntimeError("calendar changed while adding sides; refusing to extend edited meal")
            return None

        return self.write_once(
            marker,
            find,
            lambda: self.request(
                "POST",
                "/api/households/mealplans",
                json={
                    "date": str(slot.date),
                    "entryType": slot.meal_type,
                    "recipeId": recipe.key,
                    "recipeScale": slot.servings / recipe.servings,
                    "text": marker,
                },
            ),
        )

    def list_for(self, name: str, marker: str):
        return self.write_once(
            marker,
            lambda: next(
                (
                    x
                    for x in self.pages("/api/households/shopping/lists")
                    if (x.get("extras") or {}).get("meal_planner") == marker
                ),
                None,
            ),
            lambda: self.request(
                "POST",
                "/api/households/shopping/lists",
                json={"name": name, "extras": {"meal_planner": marker}},
            ),
        )

    def save_line(self, list_id: str, line: dict, marker: str):
        payload = {k: v for k, v in line.items() if k not in {"food_name", "unit_name"}}
        payload.update(shoppingListId=list_id, extras={"meal_planner": marker})

        def find():
            data = self.request("GET", f"/api/households/shopping/lists/{list_id}")
            return next(
                (
                    x
                    for x in data.get("listItems", [])
                    if (x.get("extras") or {}).get("meal_planner") == marker
                ),
                None,
            )

        return self.write_once(
            marker, find, lambda: self.request("POST", "/api/households/shopping/items", json=payload)
        )

    def import_recipe(self, recipe: Recipe) -> Recipe:
        """Recover ambiguous imports by source URL; verify content before using the recipe."""
        marker = "import:" + hashlib.sha256(recipe.source_url.encode()).hexdigest()[:24]

        def find():
            for raw in self.recipes():
                if (raw.get("orgURL") or "").rstrip("/") == recipe.source_url.rstrip("/"):
                    return raw
            return None

        origin_key = "import-origin:" + marker
        origin = self.state.get(origin_key)
        if not origin:
            origin = "existing" if find() else "created"
            self.state.set(origin_key, origin)
        saved = self.write_once(marker, find, lambda: self._import(recipe))
        if not saved:
            raise RuntimeError("previously imported recipe removed; refusing automatic recreation")
        raw = self.recipe(saved["id"])
        # The importer may normalize source text. Restore exact vetted fields instead of accepting losses.
        patch = {
            "orgURL": recipe.source_url,
            "recipeServings": recipe.servings,
            "totalTime": f"PT{recipe.total_minutes:g}M",
            "name": recipe.name,
            "recipeIngredient": [{"note": t, "originalText": t} for t in recipe.ingredient_texts()],
            "recipeInstructions": [{"text": t} for t in recipe.instructions],
        }
        # Do not replace structured ingredients if content already matches.
        try:
            actual = from_mealie(raw)
        except (ValueError, TypeError, KeyError):
            actual = None
        if (
            not actual
            or actual.ingredient_texts() != recipe.ingredient_texts()
            or actual.instructions != recipe.instructions
            or actual.servings != recipe.servings
            or actual.name != recipe.name
            or actual.source_url != recipe.source_url
            or actual.total_minutes != recipe.total_minutes
        ):
            if origin == "existing":
                raise RuntimeError(
                    "existing source recipe differs from vetted source; refusing to overwrite it"
                )
            self.request("PATCH", f"/api/recipes/{quote(raw['slug'], safe='')}", json=patch)
        raw = self.recipe(saved["id"])
        if not raw.get("image"):
            try:
                self.request(
                    "POST", f"/api/recipes/{quote(raw['slug'], safe='')}/image", json={"url": recipe.image}
                )
            except RuntimeError:
                image = fetch_public(recipe.image, self.settings.runtime.request_timeout_seconds, binary=True)
                if image.startswith(b"\x89PNG\r\n\x1a\n"):
                    extension, mime = "png", "image/png"
                elif image.startswith(b"\xff\xd8\xff"):
                    extension, mime = "jpg", "image/jpeg"
                elif image.startswith(b"RIFF") and image[8:12] == b"WEBP":
                    extension, mime = "webp", "image/webp"
                else:
                    raise ValueError("unsupported or invalid source photo")
                self.request(
                    "PUT",
                    f"/api/recipes/{quote(raw['slug'], safe='')}/image",
                    files={"image": ("recipe." + extension, image, mime)},
                    data={"extension": extension},
                )
        result = from_mealie(self.recipe(saved["id"]))
        if (
            not result.image
            or result.ingredient_texts() != recipe.ingredient_texts()
            or result.instructions != recipe.instructions
            or result.servings != recipe.servings
            or result.name != recipe.name
            or result.total_minutes != recipe.total_minutes
            or result.source_url != recipe.source_url
        ):
            raise RuntimeError("import verification failed; recipe saved but not scheduled")
        return result

    def _import(self, recipe: Recipe):
        try:
            slug = self.request("POST", "/api/recipes/create/url", json={"url": recipe.source_url})
        except APIError as exc:
            # Check for a recipe created before a scraper/image failure before trying the fallback.
            if any(
                (r.get("orgURL") or "").rstrip("/") == recipe.source_url.rstrip("/") for r in self.recipes()
            ):
                return
            if exc.status not in {400, 422}:
                raise
            slug = self.request(
                "POST",
                "/api/recipes/create/html-or-json",
                json={"data": json.dumps(recipe.schema_data), "url": recipe.source_url},
            )
        if slug:
            raw = self.recipe(slug if isinstance(slug, str) else slug["slug"])
            if raw.get("orgURL") != recipe.source_url:
                self.request(
                    "PATCH", "/api/recipes/" + quote(raw["slug"], safe=""), json={"orgURL": recipe.source_url}
                )


def identity(value) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True, default=str).encode()).hexdigest()[:24]
