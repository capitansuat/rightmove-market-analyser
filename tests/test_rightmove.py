from datetime import datetime, timezone

import pytest

from rightmove import ListingStatus, normalize_status, parse_listing, property_id


@pytest.mark.parametrize(("raw", "expected"), [
    ("Available", ListingStatus.AVAILABLE),
    ("Sold STC", ListingStatus.SOLD_STC),
    ("SSTC", ListingStatus.SOLD_STC),
    ("Under Offer", ListingStatus.UNDER_OFFER),
    ("Sale Agreed", ListingStatus.SALE_AGREED),
    ("Reserved", ListingStatus.RESERVED),
    ("Withdrawn", ListingStatus.REMOVED),
    ("Something new", ListingStatus.UNKNOWN),
])
def test_normalize_status(raw, expected):
    assert normalize_status(raw) == expected


def test_parse_listing_keeps_normalized_and_raw_status():
    item = parse_listing({
        "id": 12345678, "displayAddress": "1 Test Road", "displayStatus": "Under Offer",
        "price": {"amount": 450000}, "firstVisibleDate": "2024-01-01T00:00:00Z",
        "propertySubType": "Semi-Detached",
    }, datetime(2024, 1, 11, tzinfo=timezone.utc))
    assert item["status"] == "UNDER_OFFER"
    assert item["raw_status"] == "Under Offer"
    assert item["dom"] == 10


def test_property_id_accepts_id_and_url():
    assert property_id("12345678") == "12345678"
    assert property_id("https://www.rightmove.co.uk/properties/87654321#/media") == "87654321"


def test_property_id_rejects_bad_value():
    with pytest.raises(ValueError):
        property_id("not-a-property")
