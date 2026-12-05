"""A read-only copy of the public directory.

The writer stays one process. This one polls ``GET /networks`` there and
serves the last list it fetched. It does not open the registry database,
does not take the registry key, and does not assign sequence numbers.
"""

from __future__ import annotations

import asyncio
import json
import os
import threading
import urllib.error
import urllib.request
from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import urlsplit

from network_registry.catalog import Network

_TIMEOUT = 10
# Cloudflare answers 403 to the default Python-urllib User-Agent.
_UA = "Mozilla/5.0 (compatible; acn-directory-mirror/1.0)"


class MirrorError(Exception):
    """The upstream list could not be read. The previous list stays."""


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):  # noqa: ANN001
        return None


def upstream_url(value: str) -> str:
    """The writer origin. https only, no userinfo, no path."""
    parsed = urlsplit(value.strip())
    if (
        parsed.scheme != "https"
        or not parsed.hostname
        or parsed.username
        or parsed.password
        or parsed.path not in {"", "/"}
        or parsed.query
        or parsed.fragment
    ):
        raise ValueError("mirror upstream must be an https origin")
    return f"https://{parsed.netloc}"


def networks_from_payload(payload: object) -> tuple[Network, ...]:
    """The public list, in the writer's order. A bad payload is refused."""
    if not isinstance(payload, dict):
        raise MirrorError("networks payload is not an object")
    rows = payload.get("networks")
    if not isinstance(rows, list):
        raise MirrorError("networks payload has no list")
    records: list[Network] = []
    seen: set[str] = set()
    for row in rows:
        records.append(_network(row, seen))
    return tuple(records)


def _network(row: object, seen: set[str]) -> Network:
    if not isinstance(row, dict):
        raise MirrorError("network record is not an object")
    network_id = row.get("network_id")
    name = row.get("name")
    framework = row.get("framework")
    gateway_url = row.get("gateway_url")
    listed = row.get("listed")
    seq = row.get("seq")
    if (
        not isinstance(network_id, str)
        or not isinstance(name, str)
        or not isinstance(framework, str)
        or not isinstance(gateway_url, str)
        or not isinstance(listed, bool)
        or not isinstance(seq, int)
        or isinstance(seq, bool)
        or network_id in seen
    ):
        raise MirrorError("network record is incomplete")
    seen.add(network_id)
    reported_at = row.get("reported_at")
    agents = row.get("agents")
    subnets = row.get("subnets")
    if reported_at is None:
        agents = None
        subnets = None
    elif (
        not isinstance(reported_at, str)
        or not isinstance(agents, int)
        or isinstance(agents, bool)
        or not isinstance(subnets, int)
        or isinstance(subnets, bool)
    ):
        raise MirrorError("reported stats are incomplete")
    return Network(
        name=name,
        network_id=network_id,
        framework=framework,
        gateway_url=gateway_url,
        listed=listed,
        seq=seq,
        agents=agents,
        subnets=subnets,
        reported_at=reported_at,
    )


def fetch_networks(origin: str) -> tuple[Network, ...]:
    """GET the writer's public list. Redirects are not followed."""
    request = urllib.request.Request(
        f"{upstream_url(origin)}/networks",
        headers={"User-Agent": _UA, "Accept": "application/json"},
    )
    opener = urllib.request.build_opener(_NoRedirect)
    try:
        with opener.open(request, timeout=_TIMEOUT) as response:
            if response.status != 200:
                raise MirrorError(f"upstream answered {response.status}")
            payload = json.loads(response.read().decode())
    except MirrorError:
        raise
    except (urllib.error.URLError, OSError, json.JSONDecodeError, ValueError) as exc:
        raise MirrorError(str(exc)) from exc
    return networks_from_payload(payload)


class Mirror:
    """The last public list. A failed poll leaves it in place."""

    def __init__(
        self,
        records: tuple[Network, ...] = (),
        *,
        fetched_at: str | None = None,
        upstream: str = "",
        interval: float = 60,
        snapshot_path: str = "",
    ) -> None:
        self._lock = threading.Lock()
        self._records = records
        self.fetched_at = fetched_at
        self.upstream = upstream
        self.interval = interval
        self.snapshot_path = snapshot_path

    def listed(self) -> tuple[Network, ...]:
        with self._lock:
            return tuple(record for record in self._records if record.listed)

    def get(self, network_id: str) -> Network | None:
        with self._lock:
            for record in self._records:
                if record.network_id == network_id:
                    return record
        return None

    def replace(self, records: tuple[Network, ...], fetched_at: str) -> None:
        with self._lock:
            self._records = records
            self.fetched_at = fetched_at
        if self.snapshot_path:
            _write_snapshot(self.snapshot_path, records, fetched_at)

    def refresh(self) -> None:
        """Pull the writer. Any failure keeps the previous list."""
        if not self.upstream:
            return
        try:
            records = fetch_networks(self.upstream)
        except MirrorError:
            return
        self.replace(records, datetime.now(UTC).isoformat())

    async def poll(self) -> None:
        while True:
            await asyncio.to_thread(self.refresh)
            await asyncio.sleep(self.interval)

    @classmethod
    def from_env(cls) -> Mirror:
        snapshot = os.environ.get("MIRROR_SNAPSHOT", "/data/mirror.json")
        records: tuple[Network, ...] = ()
        fetched_at: str | None = None
        loaded = _read_snapshot(snapshot)
        if loaded is not None:
            records, fetched_at = loaded
        interval = float(os.environ.get("MIRROR_INTERVAL", "60"))
        return cls(
            records,
            fetched_at=fetched_at,
            upstream=upstream_url(os.environ["MIRROR_UPSTREAM"]),
            interval=interval,
            snapshot_path=snapshot,
        )


def _write_snapshot(path: str, records: tuple[Network, ...], fetched_at: str) -> None:
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    body = {
        "fetched_at": fetched_at,
        "networks": [_snapshot_record(record) for record in records],
    }
    temporary = target.with_suffix(target.suffix + ".tmp")
    temporary.write_text(json.dumps(body))
    temporary.replace(target)


def _read_snapshot(path: str) -> tuple[tuple[Network, ...], str] | None:
    target = Path(path)
    if not target.is_file():
        return None
    try:
        payload = json.loads(target.read_text())
        fetched_at = payload["fetched_at"]
        records = networks_from_payload(payload)
        if not isinstance(fetched_at, str):
            return None
    except (OSError, json.JSONDecodeError, MirrorError, KeyError, TypeError):
        return None
    return records, fetched_at


def _snapshot_record(network: Network) -> dict[str, str | bool | int | None]:
    record: dict[str, str | bool | int | None] = {
        "name": network.name,
        "network_id": network.network_id,
        "framework": network.framework,
        "gateway_url": network.gateway_url,
        "listed": network.listed,
        "seq": network.seq,
    }
    if network.reported_at is not None:
        record["agents"] = network.agents
        record["subnets"] = network.subnets
        record["reported_at"] = network.reported_at
    return record
