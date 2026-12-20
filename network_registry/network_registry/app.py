"""HTTP process for the network directory.

This process is not an ACN network and it is not mounted on ``acn.api:app``.
It only introduces a caller to a network's gateway. Registering an
already-running network writes a row in this process's own database.

From the ACN repo root:

    uv run --project network_registry uvicorn network_registry.app:app --host 127.0.0.1 --port 8010
"""

import asyncio
import contextlib
import os
import re
import secrets
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import datetime
from pathlib import Path
from urllib.parse import urlsplit

from fastapi import FastAPI, HTTPException, Request, Response
from fastapi.responses import HTMLResponse, PlainTextResponse
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from network_registry.catalog import NETWORKS, Network
from network_registry.mirror import Mirror
from network_registry.page import page_lang, render_acnlist, render_start_network
from network_registry.store import Collision, Store

_ID = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,62}[a-z0-9])?")
_LOCAL_HOSTS = frozenset({"localhost", "127.0.0.1", "testserver"})


def skill_md_text() -> str:
    """ACN skill document served at ``/skill.md`` on this directory host."""
    here = Path(__file__).resolve()
    for candidate in (
        here.parents[2] / "skills" / "acn" / "SKILL.md",
        here.parents[1] / "skills" / "acn" / "SKILL.md",
    ):
        if candidate.is_file():
            return candidate.read_text(encoding="utf-8")
    raise FileNotFoundError("skills/acn/SKILL.md")


def page_origin(request: Request) -> str:
    """Origin for links on this page. A public http host is served as https."""
    parsed = urlsplit(str(request.base_url))
    host = parsed.hostname or ""
    scheme = parsed.scheme
    forwarded = request.headers.get("x-forwarded-proto", "").split(",")[0].strip().lower()
    if forwarded in {"http", "https"}:
        scheme = forwarded
    if scheme == "http" and host not in _LOCAL_HOSTS:
        scheme = "https"
    port = parsed.port
    netloc = host
    if port and not ((scheme == "https" and port == 443) or (scheme == "http" and port == 80)):
        netloc = f"{host}:{port}"
    return f"{scheme}://{netloc}"
_RESERVED_IDS = frozenset({"public", "system"})


def _name_ok(cls: type[BaseModel], value: str) -> str:
    cleaned = " ".join(value.split())
    if not cleaned or len(cleaned) > 80:
        raise ValueError("invalid name")
    return cleaned


def _id_ok(cls: type[BaseModel], value: str) -> str:
    if value in _RESERVED_IDS or _ID.fullmatch(value) is None:
        raise ValueError("invalid network id")
    return value


def _framework_ok(cls: type[BaseModel], value: str) -> str:
    if _ID.fullmatch(value) is None or len(value) > 32:
        raise ValueError("invalid framework")
    return value


def _gateway_ok(cls: type[BaseModel], value: str) -> str:
    parsed = urlsplit(value)
    host = parsed.hostname or ""
    if (
        parsed.scheme != "https"
        or not host
        or parsed.username
        or parsed.password
        or host in {"localhost", "127.0.0.1"}
    ):
        raise ValueError("gateway must be an https URL")
    return value


class Registration(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str
    network_id: str
    framework: str
    gateway_url: str
    listed: bool

    _name = field_validator("name")(_name_ok)
    _id = field_validator("network_id")(_id_ok)
    _framework = field_validator("framework")(_framework_ok)
    _gateway = field_validator("gateway_url")(_gateway_ok)


def _reported_ok(cls: type[BaseModel], value: str) -> str:
    try:
        datetime.fromisoformat(value)
    except ValueError:
        raise ValueError("reported_at must be an ISO 8601 timestamp") from None
    return value


class Correction(BaseModel):
    """Fields a registration may change. The id and the sequence number never move."""

    model_config = ConfigDict(extra="forbid")

    name: str | None = None
    framework: str | None = None
    gateway_url: str | None = None
    listed: bool | None = None
    # Self-reported by the network itself. The directory does not verify them.
    agents: int | None = Field(default=None, ge=0)
    subnets: int | None = Field(default=None, ge=0)
    reported_at: str | None = None

    _name = field_validator("name")(_name_ok)
    _framework = field_validator("framework")(_framework_ok)
    _gateway = field_validator("gateway_url")(_gateway_ok)
    _reported = field_validator("reported_at")(_reported_ok)

    @model_validator(mode="after")
    def at_least_one_field(self) -> "Correction":
        if all(
            value is None
            for value in (
                self.name,
                self.framework,
                self.gateway_url,
                self.listed,
                self.agents,
                self.subnets,
                self.reported_at,
            )
        ):
            raise ValueError("nothing to change")
        return self


def create_app(store: Store | None = None, mirror: Mirror | None = None) -> FastAPI:
    """The writer, or a read-only mirror when ``MIRROR_UPSTREAM`` is set.

    Passing ``store`` keeps the writer. Passing ``mirror`` keeps the mirror.
    The process default follows the environment only when neither is passed.
    """
    upstream = os.environ.get("MIRROR_UPSTREAM", "").strip()
    use_mirror = mirror is not None or (store is None and bool(upstream))
    lang = page_lang(os.environ.get("PAGE_LANG"))

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        if use_mirror:
            chosen_mirror = mirror if mirror is not None else Mirror.from_env()
            app.state.mirror = chosen_mirror
            app.state.store = None
            task = None
            if chosen_mirror.upstream:
                task = asyncio.create_task(chosen_mirror.poll())
            try:
                yield
            finally:
                if task is not None:
                    task.cancel()
                    with contextlib.suppress(asyncio.CancelledError):
                        await task
            return
        chosen = store if store is not None else Store(os.environ.get("REGISTRY_DB", "registry.db"))
        chosen.seed(NETWORKS)
        app.state.store = chosen
        app.state.mirror = None
        app.state.registry_key = os.environ.get("REGISTRY_KEY", "")
        yield

    app = FastAPI(
        title="ACN Network Registry",
        description="Introduces a caller to a network gateway. Does not carry the call.",
        version="0.1.0",
        lifespan=lifespan,
    )

    @app.get("/", response_class=HTMLResponse)
    def acnlist(request: Request) -> HTMLResponse:
        """Public directory page. Rows are the listed networks."""
        origin = page_origin(request)
        return HTMLResponse(render_acnlist(_catalog(request).listed(), lang, origin))

    @app.get("/start", response_class=HTMLResponse)
    def start_network() -> HTMLResponse:
        """Steps for starting another native ACN. Does not register it."""
        return HTMLResponse(render_start_network(lang))

    @app.get("/skill.md", response_class=PlainTextResponse)
    def skill_md() -> str:
        """Serve the ACN skill so the Chinese homepage link resolves."""
        try:
            return skill_md_text()
        except FileNotFoundError:
            raise HTTPException(status_code=404, detail="skill.md not found") from None

    @app.get("/health")
    def health(request: Request) -> dict[str, str | bool | None]:
        if request.app.state.mirror is not None:
            return {
                "status": "ok",
                "mirror": True,
                "fetched_at": request.app.state.mirror.fetched_at,
            }
        return {"status": "ok"}

    @app.get("/networks")
    def list_networks(request: Request) -> dict[str, list[dict[str, str | bool | int | None]]]:
        """Listed networks only."""
        return {"networks": [_record(network) for network in _catalog(request).listed()]}

    @app.get("/networks/{network_id}")
    def read_network(network_id: str, request: Request) -> dict[str, str | bool | int | None]:
        """Introduce a known network id, including one that is not listed."""
        network = _catalog(request).get(network_id)
        if network is None:
            raise HTTPException(status_code=404, detail="network not found")
        return _record(network)

    if not use_mirror:

        @app.post("/networks", status_code=201)
        def register_network(
            body: Registration, request: Request
        ) -> dict[str, str | bool | int | None]:
            """Record a network that is already running. A duplicate id is rejected."""
            _require_key(request)
            network = Network(
                name=body.name,
                network_id=body.network_id,
                framework=body.framework,
                gateway_url=body.gateway_url,
                listed=body.listed,
            )
            try:
                stored = request.app.state.store.add(network)
            except Collision:
                raise HTTPException(status_code=409, detail="network id already registered") from None
            return _record(stored)

        @app.patch("/networks/{network_id}")
        def correct_network(
            network_id: str, body: Correction, request: Request
        ) -> dict[str, str | bool | int | None]:
            """Change a record's editable fields. The id and sequence number never move."""
            _require_key(request)
            network = request.app.state.store.update(
                network_id,
                name=body.name,
                framework=body.framework,
                gateway_url=body.gateway_url,
                listed=body.listed,
                agents=body.agents,
                subnets=body.subnets,
                reported_at=body.reported_at,
            )
            if network is None:
                raise HTTPException(status_code=404, detail="network not found")
            return _record(network)

        @app.delete("/networks/{network_id}", status_code=204)
        def remove_network(network_id: str, request: Request) -> Response:
            """Remove a record. A seeded network comes back at the next start."""
            _require_key(request)
            if not request.app.state.store.delete(network_id):
                raise HTTPException(status_code=404, detail="network not found")
            return Response(status_code=204)

    return app


def _catalog(request: Request) -> Store | Mirror:
    mirror = request.app.state.mirror
    if mirror is not None:
        return mirror
    return request.app.state.store


def _require_key(request: Request) -> None:
    expected = request.app.state.registry_key
    if not expected:
        raise HTTPException(status_code=503, detail="registry key is not configured")
    header = request.headers.get("authorization", "")
    token = header.removeprefix("Bearer ") if header.startswith("Bearer ") else ""
    if not token or len(token) != len(expected) or not secrets.compare_digest(token, expected):
        raise HTTPException(status_code=401, detail="registry key rejected")


def _record(network: Network) -> dict[str, str | bool | int | None]:
    record: dict[str, str | bool | int | None] = {
        "name": network.name,
        "network_id": network.network_id,
        "framework": network.framework,
        "gateway_url": network.gateway_url,
        "listed": network.listed,
        "seq": network.seq,
    }
    # Self-reported stats stay out of the response until the first report.
    if network.reported_at is not None:
        record["agents"] = network.agents
        record["subnets"] = network.subnets
        record["reported_at"] = network.reported_at
    return record


app = create_app()
