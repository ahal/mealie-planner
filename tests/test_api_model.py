import json
from unittest.mock import Mock

import httpx
import pytest
from conftest import REFERENCE, raw_recipe

from meal_planner.api import APIError, Mealie
from meal_planner.config import slots_for
from meal_planner.model import Model, Proposal


def make_api(settings, state, handler):
    return Mealie(
        settings, state, httpx.Client(base_url="http://mealie/", transport=httpx.MockTransport(handler))
    )


def test_ambiguous_create_recovers_without_duplicate(settings, state, recipe):
    entries, posts = [], []

    def handler(request):
        if request.method == "GET":
            return httpx.Response(200, json={"items": entries})
        payload = json.loads(request.content)
        entries.append({**payload, "id": 1})
        posts.append(payload)
        raise httpx.ReadTimeout("lost response")

    api = make_api(settings, state, handler)
    slot = slots_for(settings, REFERENCE)[0]
    api.save_meal(slot, recipe, "test-marker")
    api.save_meal(slot, recipe, "test-marker")
    assert len(posts) == 1
    assert posts[0]["recipeScale"] == 2


def test_uncertain_write_never_blindly_retried(settings, state, recipe):
    posts = []

    def handler(request):
        if request.method == "GET":
            return httpx.Response(200, json={"items": []})
        posts.append(1)
        raise httpx.ReadTimeout("unknown commit")

    api = make_api(settings, state, handler)
    slot = slots_for(settings, REFERENCE)[0]
    with pytest.raises(RuntimeError, match="transport"):
        api.save_meal(slot, recipe, "pending")
    with pytest.raises(RuntimeError, match="unresolved write"):
        api.save_meal(slot, recipe, "pending")
    assert len(posts) == 1
    assert state.status()["effect:pending"]["status"] == "pending"


def test_preserves_concurrent_manual_entry(settings, state, recipe):
    handler = Mock(
        return_value=httpx.Response(
            200, json={"items": [{"id": 9, "entryType": "dinner", "title": "Manual change"}]}
        )
    )
    api = make_api(settings, state, handler)
    assert api.save_meal(slots_for(settings, REFERENCE)[0], recipe, "manual")["id"] == 9
    assert all(call.args[0].method == "GET" for call in handler.call_args_list)


def test_pagination_and_household_cooking_date(settings, state):
    calls = []

    def handler(request):
        calls.append(request)
        if request.url.path.startswith("/api/households/self/"):
            return httpx.Response(200, json={"lastMade": "2026-12-05T12:00:00Z"})
        if request.url.path.endswith("/recipes"):
            page = int(request.url.params["page"])
            return httpx.Response(
                200, json={"items": [raw_recipe()] * (100 if page == 1 else 1), "total": 101}
            )
        return httpx.Response(200, json=raw_recipe())

    api = make_api(settings, state, handler)
    assert len(api.recipes()) == 101
    assert api.recipe("recipe-1")["lastMade"].startswith("2026-12-05")


def test_model_budget_and_response_validation(settings):
    requests = []

    def handler(request):
        requests.append(json.loads(request.content))
        return httpx.Response(
            200,
            json={
                "status": "completed",
                "usage": {"input_tokens": 4, "output_tokens": 2},
                "output": [{"type": "message", "content": [{"type": "output_text", "text": '{"meals":[]}'}]}],
            },
        )

    settings.model.max_calls = 1
    client = httpx.Client(base_url="http://model/", transport=httpx.MockTransport(handler))
    model = Model(settings, client)
    model.ask("test", {}, Proposal)
    assert requests[0]["store"] is False
    assert model.usage["input_tokens"] == 4
    assert requests[0]["text"]["format"]["schema"]["additionalProperties"] is False
    with pytest.raises(RuntimeError, match="budget"):
        model.ask("test", {}, Proposal)


def test_import_fallback_and_verification(settings, state, recipe):
    recipe = recipe.model_copy(
        update={
            "key": "url:https://example.com/source",
            "source_url": "https://example.com/source",
            "schema_data": {"@type": "Recipe", "name": "Chicken quesadilla"},
        }
    )
    api = make_api(settings, state, lambda r: httpx.Response(500))
    saved = raw_recipe(orgURL=recipe.source_url)
    reads = iter([[], [], [], [saved]])
    api.recipes = lambda: next(reads)
    api.recipe = lambda key: saved
    writes = []

    def request(method, path, **kw):
        writes.append((method, path, kw))
        if path.endswith("create/url"):
            raise APIError(method, path, 422)
        if path.endswith("html-or-json"):
            return "recipe-1"
        return None

    api.request = request
    result = api.import_recipe(recipe)
    assert result.source_url == recipe.source_url
    assert any(p.endswith("html-or-json") for _, p, _ in writes)


def test_missing_photo_does_not_pass_verification(settings, state, recipe):
    api = make_api(settings, state, lambda r: httpx.Response(500))
    saved = raw_recipe(image=None)
    api.write_once = lambda *a: saved
    api.recipes = lambda: []
    api.recipe = lambda *a: saved
    api.request = lambda *a, **k: None
    with pytest.raises(RuntimeError, match="verification"):
        api.import_recipe(recipe)


def test_existing_source_recipe_not_overwritten(settings, state, recipe):
    api = make_api(settings, state, lambda r: httpx.Response(500))
    saved = raw_recipe(name="My customized dinner", orgURL=recipe.source_url)
    api.recipes = lambda: [saved]
    api.recipe = lambda *a: saved
    api.request = Mock()
    with pytest.raises(RuntimeError, match="refusing to overwrite"):
        api.import_recipe(recipe)
    api.request.assert_not_called()


def test_deadline_not_swallowed_by_write_recovery(settings, state):
    api = make_api(settings, state, lambda r: httpx.Response(500))

    def create():
        raise TimeoutError("deadline")

    with pytest.raises(TimeoutError):
        api.write_once("deadline", lambda: None, create)
    assert state.status()["effect:deadline"]["status"] == "pending"


def test_side_write_recovers_timeout_and_preserves_deleted_side(settings, state, recipe):
    slot = slots_for(settings, REFERENCE)[0]
    parent = {
        "id": 1,
        "date": str(slot.date),
        "entryType": slot.meal_type,
        "recipeId": "main-id",
        "recipeScale": 1,
        "text": "planner-main",
    }
    entries, posts = [parent], []

    def handler(request):
        if request.method == "GET":
            return httpx.Response(200, json={"items": entries})
        payload = json.loads(request.content)
        entries.append({**payload, "id": 2})
        posts.append(payload)
        raise httpx.ReadTimeout("lost side response")

    api = make_api(settings, state, handler)
    marker = "planner-main:side:0"
    side = api.save_meal(slot, recipe, marker, companion_of=parent)
    assert side["recipeId"] == recipe.key
    assert side["recipeScale"] == 2
    api.save_meal(slot, recipe, marker, companion_of=parent)
    assert len(posts) == 1
    entries.pop()
    assert api.save_meal(slot, recipe, marker, companion_of=parent) is None
    assert len(posts) == 1


@pytest.mark.parametrize("change", ["replacement", "manual", "removed"])
def test_side_write_refuses_changed_calendar(settings, state, recipe, change):
    slot = slots_for(settings, REFERENCE)[0]
    parent = {"id": 1, "entryType": slot.meal_type, "recipeId": "main-id", "text": "planner-main"}
    entries = [dict(parent)]
    if change == "replacement":
        entries[0]["recipeId"] = "different-main"
    elif change == "manual":
        entries.append({"id": 2, "entryType": slot.meal_type, "title": "Manual"})
    else:
        entries = []
    handler = Mock(return_value=httpx.Response(200, json={"items": entries}))
    api = make_api(settings, state, handler)
    with pytest.raises(RuntimeError, match="calendar changed"):
        api.save_meal(slot, recipe, "planner-main:side:0", companion_of=parent)
    assert all(call.args[0].method == "GET" for call in handler.call_args_list)


@pytest.mark.parametrize("existing", [None, "complete", "main", "side"])
def test_model_review_classifies_from_full_recipe(settings, recipe, existing):
    recipe.meal_role = existing
    payloads = []

    def handler(request):
        payloads.append(json.loads(request.content))
        review = {
            "key": recipe.key,
            "verdict": "eligible",
            "dish_family": "quesadilla",
            "inspected_ingredients": recipe.ingredient_texts(),
            "reason": "Needs an accompaniment",
            "meal_role": "main",
        }
        return httpx.Response(
            200,
            json={
                "status": "completed",
                "output": [
                    {
                        "type": "message",
                        "content": [{"type": "output_text", "text": json.dumps({"reviews": [review]})}],
                    }
                ],
            },
        )

    model = Model(settings, httpx.Client(base_url="http://model/", transport=httpx.MockTransport(handler)))
    assert model.review([recipe], []) == {recipe.key: "quesadilla"}
    assert recipe.meal_role == (existing or "main")
    candidate = json.loads(payloads[0]["input"])["candidates"][0]
    assert candidate["meal_role"] == existing
    assert candidate["ingredients"] == recipe.ingredient_texts()
    assert candidate["instructions"] == recipe.instructions
    assert "Do not assume serving suggestions are included" in payloads[0]["instructions"]


@pytest.mark.parametrize("lost_response", [False, True])
def test_remember_role_merges_extras_and_recovers_timeout(settings, state, recipe, lost_response):
    raw = raw_recipe(extras={"other": "keep this"})
    patches = []

    def handler(request):
        if request.method == "GET":
            return httpx.Response(200, json=raw)
        payload = json.loads(request.content)
        patches.append(payload)
        raw.update(payload)
        if lost_response:
            raise httpx.ReadTimeout("lost metadata response")
        return httpx.Response(200, json=raw)

    settings.requirements.history_sources = []
    api = make_api(settings, state, handler)
    recipe.meal_role = "main"
    api.remember_meal_role(recipe)
    api.remember_meal_role(recipe)
    assert patches == [{"extras": {"other": "keep this", "meal_planner_role": "main"}}]


def test_remember_role_preserves_manual_override(settings, state, recipe):
    settings.requirements.history_sources = []
    handler = Mock(
        return_value=httpx.Response(200, json=raw_recipe(extras={"meal_planner_role": "complete"}))
    )
    api = make_api(settings, state, handler)
    recipe.meal_role = "main"
    with pytest.raises(ValueError, match="classification changed"):
        api.remember_meal_role(recipe)
    assert all(call.args[0].method == "GET" for call in handler.call_args_list)
