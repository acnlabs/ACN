"""Nested model quotes resolve by full id, not a same-name path tail."""

from __future__ import annotations

import importlib.util
import io
import json
from pathlib import Path

import pytest


def _load(monkeypatch: pytest.MonkeyPatch, book_path: Path):
    """Import the quote script after pointing it at an isolated price file.

    ``LOCAL_BOOK`` is captured at import, so the env must be set first.
    """
    monkeypatch.setenv("COMICLAW_MODEL_PRICES_FILE", str(book_path))
    monkeypatch.setenv("COMICLAW_HOST_CURRENCY", "CNY")
    repo_root = Path(__file__).resolve().parents[2]
    script_path = repo_root / "scripts" / "comiclaw" / "quote_model_prices.py"
    spec = importlib.util.spec_from_file_location("_test_quote_model_prices", script_path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _write_book(path: Path, rows: list[dict[str, object]]) -> None:
    path.write_text(json.dumps(rows), encoding="utf-8")


def _run(
    quote,
    monkeypatch: pytest.MonkeyPatch,
    model_ids: list[str],
    *,
    remote_price: tuple[float, float] | None = None,
    forbid_remote: bool = False,
) -> dict[str, object]:
    monkeypatch.setattr(quote.sys, "stdin", io.StringIO(json.dumps({"model_ids": model_ids})))
    stdout = io.StringIO()
    monkeypatch.setattr(quote.sys, "stdout", stdout)

    def _remote(_mid: str) -> tuple[float, float] | None:
        if forbid_remote:
            raise AssertionError("external quote requested")
        return remote_price

    quote.fetch_tokenplan_page = _remote
    assert quote.main() == 0
    payload = json.loads(stdout.getvalue())
    assert isinstance(payload, dict)
    return payload


def test_catalog_full_id_is_not_hidden_by_local_short_name(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Local ``v1/small`` at 1/2 must not hide catalog ``v2/group/small`` at 12/24."""
    book = tmp_path / "model_prices.json"
    _write_book(
        book,
        [
            {
                "model_id": "v1/small",
                "input_price_cny_per_million": 1,
                "output_price_cny_per_million": 2,
            }
        ],
    )
    quote = _load(monkeypatch, book)
    quote.fetch_catalog = lambda: [
        {
            "id": "v2/group/small",
            "input_price_cny_per_million": 12,
            "output_price_cny_per_million": 24,
        }
    ]

    payload = _run(quote, monkeypatch, ["v2/group/small", "v1/small"], forbid_remote=True)

    assert payload == {
        "model_prices": [
            {
                "model_id": "v2/group/small",
                "input_price_per_million": 12.0,
                "output_price_per_million": 24.0,
            },
            {
                "model_id": "v1/small",
                "input_price_per_million": 1.0,
                "output_price_per_million": 2.0,
            },
        ]
    }


def test_short_tail_is_not_a_cache_or_lookup_key(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A path tail must not be stored, and asking for it must not quote a nested id."""
    book = tmp_path / "model_prices.json"
    _write_book(
        book,
        [
            {
                "model_id": "v1/small",
                "input_price_cny_per_million": 1,
                "output_price_cny_per_million": 2,
            },
            {
                "model_id": "v2/group/small",
                "input_price_cny_per_million": 12,
                "output_price_cny_per_million": 24,
            },
        ],
    )
    quote = _load(monkeypatch, book)
    catalog = [
        {
            "id": "v2/group/small",
            "input_price_cny_per_million": 12,
            "output_price_cny_per_million": 24,
        }
    ]
    quote.fetch_catalog = lambda: catalog

    local = quote.load_local_book()
    indexed = quote.index_catalog(catalog)
    assert set(local) == {"v1/small", "v2/group/small"}
    assert local["v1/small"] == (1.0, 2.0)
    assert local["v2/group/small"] == (12.0, 24.0)
    assert set(indexed) == {"v2/group/small"}

    payload = _run(quote, monkeypatch, ["small", "group/small"], remote_price=None)
    assert payload == {"model_prices": []}
