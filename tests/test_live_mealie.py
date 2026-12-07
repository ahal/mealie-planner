"""Opt-in integration test. Refuses any destination other than a disposable loopback server."""

import os
from urllib.parse import urlparse

import httpx
import pytest
from conftest import REFERENCE, FakeModel, raw_recipe

from meal_planner.api import Mealie
from meal_planner.planner import Planner


@pytest.mark.skipif(not os.getenv("LIVE_MEALIE_URL"), reason="requires disposable Mealie on loopback")
def test_real_mealie_write_readback_and_retry(settings, state, monkeypatch):
    url = os.environ["LIVE_MEALIE_URL"]
    assert urlparse(url).hostname in {"127.0.0.1", "localhost"}, "never run against a household server"
    with httpx.Client(base_url=url, timeout=30) as client:
        login = client.post(
            "/api/auth/token", data={"username": "changeme@example.com", "password": "MyPassword"}
        )
        assert login.status_code == 200, "disposable server must have its initial synthetic administrator"
        monkeypatch.setenv("TEST_MEALIE_TOKEN", login.json()["access_token"])
    settings.mealie.url = url
    api = Mealie(settings, state)
    try:
        # Seed real food/unit identities so the shopping calculation exercises parsed ingredients.
        food = api.request("POST", "/api/foods", json={"name": "integration carrot"})
        unit = api.request("POST", "/api/units", json={"name": "integration piece"})
        seeded = []
        for i in range(1, 5):
            raw = raw_recipe(i)
            slug = api.request("POST", "/api/recipes", json={"name": raw["name"]})
            ingredient = {"quantity": 2, "food": food, "unit": unit, "note": "", "originalText": "2 carrots"}
            api.request(
                "PATCH",
                "/api/recipes/" + slug,
                json={
                    "recipeServings": 2,
                    "totalTime": "PT20M",
                    "recipeIngredient": [ingredient],
                    "recipeInstructions": [{"text": "Cook for twenty minutes."}],
                },
            )
            seeded.append(api.recipe(slug))
        # The real metadata endpoint is essential: RecipeOut has no lastMade field.
        assert "lastMade" in seeded[0]
        planner = Planner(settings, state, api, FakeModel())
        preview = planner.run(REFERENCE, preview=True)
        assert len(preview["meals"]) == 4
        assert not api.plans("2026-12-07", "2026-12-10")
        first = planner.run(REFERENCE)
        second = planner.run(REFERENCE)
        plans = api.plans("2026-12-07", "2026-12-10")
        assert len(plans) == 4
        assert {p["recipeScale"] for p in plans} == {2}
        assert first["shopping_list_id"] == second["shopping_list_id"]
        shopping = api.request("GET", "/api/households/shopping/lists/" + first["shopping_list_id"])
        assert len(shopping["listItems"]) == 1
        assert shopping["listItems"][0]["quantity"] == 16
        # Manual quantities/checkmarks must survive a planner retry.
        item = shopping["listItems"][0]
        api.request(
            "PUT",
            "/api/households/shopping/items/" + item["id"],
            json={**item, "checked": True, "quantity": 17},
        )
        planner.run(REFERENCE)
        again = api.request("GET", "/api/households/shopping/lists/" + first["shopping_list_id"])
        assert again["listItems"][0]["checked"] is True
        assert again["listItems"][0]["quantity"] == 17
    finally:
        api.close()
