from __future__ import annotations

import ipaddress
import json
import socket
from urllib.parse import urljoin, urlparse

import httpx
from bs4 import BeautifulSoup

from .recipes import Recipe, minutes, servings


def public_url(url: str):
    parsed = urlparse(url)
    if parsed.scheme not in {"http", "https"} or not parsed.hostname or parsed.username or parsed.password:
        raise ValueError("recipe source must be a public HTTP(S) URL")
    addresses = socket.getaddrinfo(parsed.hostname, parsed.port or (443 if parsed.scheme == "https" else 80))
    if not addresses or any(not ipaddress.ip_address(a[4][0]).is_global for a in addresses):
        raise ValueError("private or non-public recipe source rejected")


def fetch_public(url: str, timeout: int = 30, binary: bool = False):
    # Separate client: never send Mealie/model credentials to recipe or image hosts.
    with httpx.Client(
        timeout=timeout, headers={"User-Agent": "MealiePlanner/0.1"}, trust_env=False
    ) as client:
        for _ in range(6):
            public_url(url)
            with client.stream("GET", url) as response:
                if response.is_redirect:
                    url = urljoin(url, response.headers["location"])
                    continue
                response.raise_for_status()
                chunks, length = [], 0
                for chunk in response.iter_bytes():
                    length += len(chunk)
                    if length > 10 * 1024 * 1024:
                        raise ValueError("recipe source exceeds 10 MiB")
                    chunks.append(chunk)
                body = b"".join(chunks)
                return body if binary else body.decode(response.encoding or "utf-8", errors="replace")
        raise ValueError("too many recipe source redirects")


def objects(value):
    if isinstance(value, dict):
        yield value
        for child in value.values():
            yield from objects(child)
    elif isinstance(value, list):
        for child in value:
            yield from objects(child)


def instructions(value):
    if isinstance(value, str):
        return [BeautifulSoup(value, "html.parser").get_text(" ", strip=True)]
    if isinstance(value, list):
        return [text for item in value for text in instructions(item)]
    if isinstance(value, dict):
        return instructions(value.get("itemListElement") or value.get("text") or [])
    return []


def source_recipe(url: str, html: str) -> Recipe:
    soup = BeautifulSoup(html, "html.parser")
    found = []
    for script in soup.find_all("script", type="application/ld+json"):
        try:
            found.extend(
                obj
                for obj in objects(json.loads(script.string or script.get_text()))
                if "Recipe"
                in ([obj.get("@type")] if isinstance(obj.get("@type"), str) else obj.get("@type", []))
            )
        except (ValueError, TypeError):
            continue
    # Plugins can publish the same recipe in multiple JSON-LD scripts.
    unique = {json.dumps(obj, sort_keys=True): obj for obj in found}
    if len(unique) != 1:
        raise ValueError(f"source must contain exactly one structured recipe; found {len(unique)}")
    data = next(iter(unique.values()))
    image = data.get("image", "")
    image = image[0] if isinstance(image, list) and image else image
    image = image.get("url", "") if isinstance(image, dict) else image
    if not image:
        raise ValueError("source recipe has no photo")
    serving_count = servings(data.get("recipeYield"))
    total = minutes(data.get("totalTime"))
    if not total:
        # Many publishers expose prep/cook durations without totalTime.
        total = (minutes(data.get("prepTime")) or 0) + (minutes(data.get("cookTime")) or 0)
    if not total:
        raise ValueError("source recipe has no interpretable total, prep or cooking time")
    ingredients = data.get("recipeIngredient") or []
    if not ingredients or not all(isinstance(i, str) and i.strip() for i in ingredients):
        raise ValueError("missing source ingredients")
    categories = data.get("recipeCategory") or []
    if isinstance(categories, str):
        categories = [categories]
    return Recipe(
        key="url:" + url,
        name=BeautifulSoup(data["name"], "html.parser").get_text(),
        source_url=url,
        image=urljoin(url, image),
        servings=serving_count,
        total_minutes=total,
        ingredients=[{"note": BeautifulSoup(i, "html.parser").get_text()} for i in ingredients],
        instructions=instructions(data.get("recipeInstructions")),
        categories=categories,
        schema_data=data,
    )
