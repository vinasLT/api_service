from types import SimpleNamespace

from config import settings
from services.cloudflare_cache import hidden_vin_page_urls

VIN = "2fmdk48cx8ba91950"


def _row(**overrides):
    values = {
        "base_site": "copart",
        "lot_id": "1",
        "year": 2018,
        "make": "Honda",
        "model": "Accord",
        "vin": VIN,
    }
    return SimpleNamespace(**{**values, **overrides})


def test_hidden_vin_purge_includes_lot_pages_and_the_vin_hub(monkeypatch):
    monkeypatch.setattr(settings, "SITE_URL", "https://vinas.lt/")
    monkeypatch.setattr(settings, "SITEMAP_LANGUAGES", ["en", "lt"])

    urls = hidden_vin_page_urls(f" {VIN} ", [_row()])

    assert urls == [
        "https://vinas.lt/en/lot/copart/1/2018-honda-accord-2fmdk48cx8ba91950",
        "https://vinas.lt/lt/lot/copart/1/2018-honda-accord-2fmdk48cx8ba91950",
        "https://vinas.lt/en/vin/2FMDK48CX8BA91950",
        "https://vinas.lt/lt/vin/2FMDK48CX8BA91950",
    ]


def test_hidden_vin_purge_keeps_the_hub_when_the_row_has_no_lot_path(monkeypatch):
    monkeypatch.setattr(settings, "SITE_URL", "https://vinas.lt")
    monkeypatch.setattr(settings, "SITEMAP_LANGUAGES", ["en", "lt"])

    urls = hidden_vin_page_urls(VIN, [_row(base_site=None)])

    assert urls == [
        "https://vinas.lt/en/vin/2FMDK48CX8BA91950",
        "https://vinas.lt/lt/vin/2FMDK48CX8BA91950",
    ]
