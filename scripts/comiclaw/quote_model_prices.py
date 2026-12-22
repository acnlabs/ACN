#!/usr/bin/env python3
"""EXAMPLE Comiclaw quote hook (TokenPlan) — not Host-operated pricing.

Agents own their prices: fetch from your provider, keep a local book if you
want, report Host market currency. Copy this pattern; do not expect Host
staff to maintain your ``model_prices`` file.

Local TokenPlan stickers and scraped ¥ pages are CNY. stdout is Host market
currency (AgentPlanet: USD / million tokens, no currency field) — see
``COMICLAW_CNY_PER_USD`` (default 7.2).
"""
from __future__ import annotations

import json
import os
import re
import sys
import time
import urllib.error
import urllib.request
from typing import Any

PROVIDER = (os.environ.get("ACN_PROVIDER") or "tencenttokenplan").strip() or "tencenttokenplan"
MODELS_URL = (
    os.environ.get("ACN_PROVIDER_MODELS_URL")
    or "https://api.lkeap.cloud.tencent.com/plan/v3/models"
).strip()
API_KEY = (os.environ.get("ACN_PROVIDER_API_KEY") or "").strip()
LOCAL_BOOK = (
    os.environ.get("COMICLAW_MODEL_PRICES_FILE")
    or os.path.expanduser("~/.config/comiclaw/model_prices.json")
)


def _finite(v: Any) -> float | None:
    try:
        n = float(v)
    except (TypeError, ValueError):
        return None
    if n != n or n < 0:
        return None
    return n


def _max_age_hours() -> float | None:
    """If set, an older local book file is treated as empty (agent must re-fetch)."""
    n = _finite(os.environ.get("COMICLAW_MODEL_PRICES_MAX_AGE_HOURS") or "")
    return n if n is not None and n > 0 else None


def _cny_per_usd() -> float:
    n = _finite(os.environ.get("COMICLAW_CNY_PER_USD") or "7.2")
    return n if n and n > 0 else 7.2


def _host_currency() -> str:
    return (os.environ.get("COMICLAW_HOST_CURRENCY") or "USD").strip().upper() or "USD"


def _cny_to_host(inn_cny: float, out_cny: float) -> tuple[float, float]:
    """Convert vendor CNY stickers to Host market units."""
    if _host_currency() == "CNY":
        return inn_cny, out_cny
    rate = _cny_per_usd()
    return inn_cny / rate, out_cny / rate


def _round_host(n: float) -> float:
    # Enough for menu stickers; avoid binary noise.
    return float(f"{n:.6g}")


def _bare(mid: str) -> str:
    mid = mid.strip()
    return mid.split("/", 1)[-1].strip() if "/" in mid else mid


def _norm_id(mid: str) -> str:
    mid = mid.strip()
    if not mid:
        return ""
    return mid if "/" in mid else f"{PROVIDER}/{mid}"


def _quote_key(mid: str) -> str:
    """Full model id. Path tails are not cache or lookup keys."""
    return _norm_id(mid).lower()


def _row_prices_cny(row: dict[str, Any]) -> tuple[float, float] | None:
    """Extract a CNY pair from a catalog / book row."""
    # Prefer explicit CNY keys.
    for src in (row, row.get("pricing") if isinstance(row.get("pricing"), dict) else None):
        if not isinstance(src, dict):
            continue
        inn = _finite(src.get("input_price_cny_per_million"))
        out = _finite(src.get("output_price_cny_per_million"))
        if inn is not None and out is not None:
            return inn, out

    candidates = [
        ("input_price_per_million", "output_price_per_million"),
        ("prompt_price_per_million", "completion_price_per_million"),
        ("input_price", "output_price"),
        ("price_in", "price_out"),
        ("prompt", "completion"),
    ]
    pricing = row.get("pricing") if isinstance(row.get("pricing"), dict) else None
    sources = [row] + ([pricing] if pricing else [])
    for src in sources:
        for ik, ok in candidates:
            inn = _finite(src.get(ik))
            out = _finite(src.get(ok))
            if inn is None or out is None:
                continue
            if ik in ("input_price", "output_price", "prompt", "completion") and inn < 0.0001 and out < 0.0001:
                inn *= 1_000_000
                out *= 1_000_000
            # TokenPlan / local seed store CNY under these names.
            return inn, out
    return None


def fetch_catalog() -> list[dict[str, Any]]:
    headers = {"Accept": "application/json"}
    if API_KEY:
        headers["Authorization"] = f"Bearer {API_KEY}"
    req = urllib.request.Request(MODELS_URL, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=12) as resp:
            body = json.load(resp)
    except (urllib.error.URLError, TimeoutError, json.JSONDecodeError, ValueError):
        return []
    if isinstance(body, dict) and isinstance(body.get("data"), list):
        return [r for r in body["data"] if isinstance(r, dict)]
    if isinstance(body, list):
        return [r for r in body if isinstance(r, dict)]
    return []


def load_local_book() -> dict[str, tuple[float, float]]:
    """model_id → CNY (in, out) per million. Stale file (max age) → {}."""
    path = LOCAL_BOOK
    if not path or not os.path.isfile(path):
        return {}
    max_age = _max_age_hours()
    if max_age is not None:
        try:
            age_h = (time.time() - os.path.getmtime(path)) / 3600.0
        except OSError:
            return {}
        if age_h > max_age:
            return {}
    try:
        raw = json.loads(open(path, encoding="utf-8").read())
    except (OSError, json.JSONDecodeError):
        return {}
    out: dict[str, tuple[float, float]] = {}
    if not isinstance(raw, list):
        return out
    for row in raw:
        if not isinstance(row, dict):
            continue
        mid = _quote_key(str(row.get("model_id") or ""))
        pair = _row_prices_cny(row)
        if mid and pair is not None:
            out[mid] = pair
    return out


def upsert_local_book(mid: str, inn_cny: float, out_cny: float) -> None:
    """Persist a freshly looked-up CNY pair so the next ask can hit local first."""
    path = LOCAL_BOOK
    if not path:
        return
    rows: list[Any] = []
    if os.path.isfile(path):
        try:
            raw = json.loads(open(path, encoding="utf-8").read())
            if isinstance(raw, list):
                rows = raw
        except (OSError, json.JSONDecodeError):
            rows = []
    full = _norm_id(mid)
    key = full.lower()
    kept: list[dict[str, Any]] = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        rid = _norm_id(str(row.get("model_id") or ""))
        if rid.lower() == key:
            continue
        kept.append(row)
    kept.append(
        {
            "model_id": full,
            "input_price_cny_per_million": inn_cny,
            "output_price_cny_per_million": out_cny,
        }
    )
    try:
        os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
        with open(path, "w", encoding="utf-8") as fh:
            json.dump(kept, fh, ensure_ascii=False, indent=2)
            fh.write("\n")
    except OSError:
        return


def index_catalog(rows: list[dict[str, Any]]) -> dict[str, tuple[float, float]]:
    """Catalog id → CNY pair (TokenPlan vendor currency)."""
    idx: dict[str, tuple[float, float]] = {}
    for row in rows:
        rid = str(row.get("id") or row.get("model") or row.get("model_id") or "").strip()
        if not rid:
            continue
        pair = _row_prices_cny(row)
        if not pair:
            continue
        idx[_quote_key(rid)] = pair
    return idx


def lookup_price(
    book: dict[str, tuple[float, float]], mid: str
) -> tuple[float, float] | None:
    """Exact nested id first. A colliding short name is not a fallback."""
    key = mid.strip().lower()
    if not key:
        return None
    if key in book:
        return book[key]
    bare = _bare(mid).lower()
    if bare != key and bare in book:
        owners = [
            name
            for name in book
            if name == bare or name.endswith("/" + bare) or _bare(name).lower() == bare
        ]
        if len(set(owners)) == 1:
            return book[bare]
    return None


def _page_slug(mid: str) -> str:
    """TokenPlan site paths use the final segment (deepseek-flash, not deepseek/…)."""
    bare = _bare(mid)
    return bare.rsplit("/", 1)[-1].strip()


def fetch_tokenplan_page(mid: str) -> tuple[float, float] | None:
    """Scrape TokenPlan model page; amounts are ¥ (CNY)."""
    slug = _page_slug(mid)
    if not slug:
        return None
    url = f"https://tokenplan.youdao.com/models/{slug}"
    req = urllib.request.Request(url, headers={"User-Agent": "comiclaw-quote/1.0"})
    try:
        with urllib.request.urlopen(req, timeout=8) as resp:
            html = resp.read().decode("utf-8", "replace")
    except (urllib.error.URLError, TimeoutError):
        return None

    def grab(label: str) -> float | None:
        m = re.search(rf"{label}[^¥\d]{{0,40}}¥\s*([0-9]+(?:\.[0-9]+)?)", html, flags=re.I)
        return _finite(m.group(1)) if m else None

    inn = grab("标准输入") or grab("输入Token") or grab("输入")
    out = grab("标准输出") or grab("输出Token") or grab("输出")
    if inn is not None and out is not None:
        return inn, out
    # Current TokenPlan pages list idle then peak as official-price cells:
    # input, cache-hit, output, … — use the first idle input/output pair.
    official = [
        _finite(m.group(1))
        for m in re.finditer(
            r'data-label="官方价"[^>]*>\s*¥\s*([0-9]+(?:\.[0-9]+)?)',
            html,
            flags=re.I,
        )
    ]
    official = [n for n in official if n is not None]
    if len(official) >= 3:
        return official[0], official[2]
    return None


def main() -> int:
    try:
        ask = json.load(sys.stdin)
    except json.JSONDecodeError:
        print("invalid_json", file=sys.stderr)
        return 1
    if not isinstance(ask, dict):
        print("invalid_json", file=sys.stderr)
        return 1
    ids = ask.get("model_ids") if isinstance(ask.get("model_ids"), list) else []
    model_ids: list[str] = []
    seen: set[str] = set()
    for item in ids:
        mid = str(item or "").strip()[:200]
        if not mid:
            continue
        key = mid.lower()
        if key in seen:
            continue
        seen.add(key)
        model_ids.append(mid)
        if len(model_ids) >= 50:
            break
    # Host only asks when its book already missed; we still prefer a fresh local
    # cache, then provider catalog / site, then omit.
    _ = bool(ask.get("retry"))  # Host may retry; we always look up on local miss.
    local = load_local_book()
    catalog_idx = index_catalog(fetch_catalog())
    prices = []
    for mid in model_ids:
        # Match the full id in the local book, then the catalog. A shared
        # path tail must not hide the other source's exact quote.
        key = _quote_key(mid)
        pair_cny = local.get(key) or catalog_idx.get(key)
        looked_up = False
        if pair_cny is None:
            pair_cny = fetch_tokenplan_page(mid)
            looked_up = pair_cny is not None
        if pair_cny is None:
            continue
        if looked_up:
            upsert_local_book(mid, pair_cny[0], pair_cny[1])
        inn_h, out_h = _cny_to_host(pair_cny[0], pair_cny[1])
        prices.append(
            {
                "model_id": mid,
                "input_price_per_million": _round_host(inn_h),
                "output_price_per_million": _round_host(out_h),
            }
        )
    json.dump({"model_prices": prices}, sys.stdout, ensure_ascii=False)
    sys.stdout.write("\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
