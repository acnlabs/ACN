"""Nested model quotes must not fall back to a colliding short name."""

from __future__ import annotations

import importlib.util
from pathlib import Path


def _load():
    path = Path("scripts/comiclaw/quote_model_prices.py")
    spec = importlib.util.spec_from_file_location("quote_model_prices", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_colliding_short_name_is_not_used():
    quote = _load()
    book = {
        "vendor-a/family/flash": (1.0, 2.0),
        "vendor-b/other/flash": (9.0, 8.0),
        "flash": (3.0, 4.0),
    }
    pair = quote.lookup_price(book, "vendor-c/new/flash")
    assert pair is None
    exact = quote.lookup_price(book, "vendor-a/family/flash")
    assert exact == (1.0, 2.0)
