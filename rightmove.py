"""Rightmove search/detail client and stable normalization layer.

Rightmove has no public listings API. Keep all site-specific parsing here so a
markup/data-shape change is isolated and fixture-testable.
"""
from __future__ import annotations

import json
import re
import time
from collections.abc import Iterable
from datetime import datetime, timezone
from enum import Enum
from typing import Any

import httpx

DEFAULT_HEADERS = {
    "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 Chrome/120 Safari/537.36",
    "Accept-Language": "en-GB,en;q=0.9",
}
PAGE_DELAY = 0.4
SEARCH_URL = "https://www.rightmove.co.uk/property-for-sale/find.html"


class ListingStatus(str, Enum):
    AVAILABLE = "AVAILABLE"
    SOLD_STC = "SOLD_STC"
    UNDER_OFFER = "UNDER_OFFER"
    SALE_AGREED = "SALE_AGREED"
    RESERVED = "RESERVED"
    REMOVED = "REMOVED"
    UNKNOWN = "UNKNOWN"


def normalize_status(value: Any, *, removed: bool = False) -> ListingStatus:
    if removed:
        return ListingStatus.REMOVED
    text = re.sub(r"[^a-z0-9]+", " ", str(value or "").lower()).strip()
    if re.search(r"\b(sold\s+stc|sstc|sold\s+subject\s+to\s+contract)\b", text):
        return ListingStatus.SOLD_STC
    if "under offer" in text:
        return ListingStatus.UNDER_OFFER
    if "sale agreed" in text:
        return ListingStatus.SALE_AGREED
    if "reserved" in text:
        return ListingStatus.RESERVED
    if any(x in text for x in ("removed", "withdrawn", "no longer available")):
        return ListingStatus.REMOVED
    if not text or any(x in text for x in ("available", "new home", "new instruction", "reduced")):
        return ListingStatus.AVAILABLE
    return ListingStatus.UNKNOWN


def _next_data(html: str) -> dict:
    match = re.search(r'<script\s+id="__NEXT_DATA__"[^>]*>(.*?)</script>', html, re.DOTALL)
    if not match:
        raise ValueError("Rightmove page did not contain __NEXT_DATA__; its page format may have changed")
    return json.loads(match.group(1))


def _lookup_postcode(postcode: str, client: httpx.Client) -> str:
    response = client.get("https://los.rightmove.co.uk/typeahead", params={
        "query": postcode.upper().strip(), "limit": 10, "exclude": "STREET"
    })
    response.raise_for_status()
    matches = response.json().get("matches", [])
    if not matches:
        raise ValueError(f"No Rightmove location found for '{postcode}'")
    match = matches[0]
    return f"{match.get('type', 'OUTCODE')}^{match['id']}"


def parse_listing(p: dict, now: datetime | None = None) -> dict:
    now = now or datetime.now(timezone.utc)
    first_visible = p.get("firstVisibleDate")
    dom = None
    if first_visible:
        try:
            dom = max(0, (now - datetime.fromisoformat(first_visible.replace("Z", "+00:00"))).days)
        except (TypeError, ValueError):
            pass
    raw_status = p.get("displayStatus") or p.get("status") or ""
    status = normalize_status(raw_status)
    pid = p.get("id")
    return {
        "id": pid,
        "address": p.get("displayAddress", ""),
        "price": (p.get("price") or {}).get("amount"),
        "bedrooms": p.get("bedrooms"),
        "bathrooms": p.get("bathrooms"),
        "type": p.get("propertySubType") or p.get("propertyType") or "",
        "status": status.value,
        "raw_status": raw_status,
        "is_stc": status != ListingStatus.AVAILABLE,
        "dom": dom,
        "first_visible_date": first_visible,
        "added_or_reduced": p.get("addedOrReduced", ""),
        "coordinates": p.get("location"),
        "agent": p.get("customer"),
        "image": p.get("propertyImages", {}).get("mainImageSrc"),
        "url": f"https://www.rightmove.co.uk/properties/{pid}#/?channel=RES_BUY",
    }


def search(postcode: str, *, radius: float = 1.0, min_price: int | None = None,
           max_price: int | None = None, min_bedrooms: int | None = None,
           max_bedrooms: int | None = None, property_types: Iterable[str] = (),
           exclude_bungalows: bool = False, added_to_site: str = "anytime",
           keywords: str = "", must_have: Iterable[str] = (),
           dont_show: Iterable[str] = (), active_only: bool = False,
           max_results: int = 1000, client: httpx.Client | None = None) -> dict:
    own_client = client is None
    client = client or httpx.Client(headers=DEFAULT_HEADERS, timeout=20, follow_redirects=True)
    try:
        location = _lookup_postcode(postcode, client)
        requested_types = {x.strip().lower().replace("_", "-") for x in property_types if x.strip()}
        supported_types = {"detached", "semi-detached", "terraced", "flat", "bungalow", "park-home"}
        upstream_types = sorted(requested_types & supported_types)
        params = {
            "locationIdentifier": location, "radius": radius, "sortType": 6,
            "includeSSTC": "false" if active_only else "true",
            "propertyTypes": ",".join(upstream_types), "mustHave": ",".join(must_have),
            "dontShow": ",".join(dont_show), "keywords": keywords,
        }
        if str(added_to_site).lower() not in {"", "anytime", "any"}:
            params["maxDaysSinceAdded"] = added_to_site
        for key, value in (("minPrice", min_price), ("maxPrice", max_price),
                           ("minBedrooms", min_bedrooms), ("maxBedrooms", max_bedrooms)):
            if value is not None:
                params[key] = value
        listings, seen, index, advertised_total = [], set(), 0, 0
        while index < min(max_results, 1000):
            response = client.get(SEARCH_URL, params={**params, "index": index})
            response.raise_for_status()
            results = _next_data(response.text).get("props", {}).get("pageProps", {}).get("searchResults", {})
            advertised_total = int(str(results.get("resultCount", 0)).replace(",", "") or 0)
            batch = results.get("properties", [])
            if not batch:
                break
            for raw in batch:
                item = parse_listing(raw)
                if item["id"] in seen:
                    continue
                seen.add(item["id"])
                typ = item["type"].lower()
                if exclude_bungalows and "bungalow" in typ:
                    continue
                normalized_type = typ.replace(" ", "-")
                type_matches = {
                    "detached": "detached" in normalized_type and "semi" not in normalized_type,
                    "semi-detached": "semi" in normalized_type and "detached" in normalized_type,
                    "terraced": "terr" in normalized_type,
                    "flat": any(x in normalized_type for x in ("flat", "apartment", "maisonette")),
                    "bungalow": "bungalow" in normalized_type,
                    "park-home": "park" in normalized_type and "home" in normalized_type,
                }
                if requested_types and not any(type_matches.get(t, False) for t in requested_types):
                    continue
                if active_only and item["status"] != ListingStatus.AVAILABLE.value:
                    continue
                listings.append(item)
            index += 24
            if index >= advertised_total or len(seen) >= max_results:
                break
            time.sleep(PAGE_DELAY)
        listings = listings[:max_results]
        active = [x for x in listings if x["status"] == ListingStatus.AVAILABLE.value]
        return {"postcode": postcode.upper(), "radius_miles": radius,
                "rightmove_result_count": advertised_total, "total_listings": len(listings),
                "active_count": len(active), "non_active_count": len(listings) - len(active),
                "listings": listings, "result_cap": min(max_results, 1000)}
    finally:
        if own_client:
            client.close()


def _walk(value: Any):
    if isinstance(value, dict):
        yield value
        for child in value.values():
            yield from _walk(child)
    elif isinstance(value, list):
        for child in value:
            yield from _walk(child)


def _property_page_data(html: str) -> dict:
    """Decode Rightmove's indexed ``window.__PAGE_MODEL`` detail payload."""
    match = re.search(r"window\.__PAGE_MODEL\s*=\s*", html)
    if not match:
        # Some deployments still serve detail pages as ordinary Next.js data.
        return _next_data(html).get("props", {}).get("pageProps", {})
    outer, _ = json.JSONDecoder().raw_decode(html[match.end():].lstrip())
    values = json.loads(outer["data"])
    cache: dict[int, Any] = {}

    def resolve(value: Any) -> Any:
        if isinstance(value, int) and not isinstance(value, bool) and 0 <= value < len(values):
            if value in cache:
                return cache[value]
            cache[value] = None
            cache[value] = resolve(values[value])
            return cache[value]
        if isinstance(value, dict):
            return {key: resolve(child) for key, child in value.items()}
        if isinstance(value, list):
            return [resolve(child) for child in value]
        return value

    decoded = resolve(0)
    return decoded if isinstance(decoded, dict) else {}


def property_id(value: str | int) -> str:
    match = re.search(r"(?:properties/)?(\d{5,})", str(value))
    if not match:
        raise ValueError("Expected a Rightmove numeric property ID or /properties/<id> URL")
    return match.group(1)


def get_property(value: str | int, client: httpx.Client | None = None) -> dict:
    pid = property_id(value)
    own_client = client is None
    client = client or httpx.Client(headers=DEFAULT_HEADERS, timeout=20, follow_redirects=True)
    try:
        url = f"https://www.rightmove.co.uk/properties/{pid}"
        response = client.get(url)
        response.raise_for_status()
        data = _property_page_data(response.text)
        candidates = list(_walk(data))
        detail = max(candidates, key=lambda d: sum(k in d for k in (
            "propertyData", "text", "images", "floorplans", "location", "customer")), default={})
        prop = detail.get("propertyData", detail)
        text = prop.get("text") or {}
        images = prop.get("images") or prop.get("propertyImages") or []
        floorplans = prop.get("floorplans") or []
        return {
            "id": int(pid), "url": str(response.url),
            "status": normalize_status(prop.get("status") or prop.get("displayStatus")).value,
            "address": prop.get("address") or prop.get("displayAddress"),
            "price": prop.get("price"), "bedrooms": prop.get("bedrooms"),
            "bathrooms": prop.get("bathrooms"),
            "property_type": prop.get("propertySubType") or prop.get("propertyType"),
            "description": text.get("description") if isinstance(text, dict) else text,
            "features": prop.get("keyFeatures") or prop.get("features") or (
                text.get("features", []) if isinstance(text, dict) else []
            ),
            "photos": images, "floorplans": floorplans,
            "coordinates": prop.get("location"), "agent": prop.get("customer") or prop.get("agent"),
            "tenure": prop.get("tenure") or prop.get("tenureType"),
            "metadata": {k: v for k, v in prop.items() if k not in {"text", "images", "propertyImages", "floorplans"}},
            "garden_orientation": None,
            "garden_orientation_note": "Not inferred. Extension point reserved for later floorplan/map analysis.",
        }
    finally:
        if own_client:
            client.close()
