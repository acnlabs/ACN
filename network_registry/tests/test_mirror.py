"""The China page reads the writer. It does not become a second writer."""

import json
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from network_registry.app import create_app
from network_registry.catalog import Network
from network_registry.mirror import Mirror, MirrorError, networks_from_payload, upstream_url

CN = Network(
    name="ACN CN",
    network_id="acn-cn",
    framework="acn",
    gateway_url="https://acn.acnlabs.cn",
    listed=True,
    seq=2,
    agents=83,
    subnets=29,
    reported_at="2026-12-04T09:00:00+00:00",
)
HIDDEN = Network(
    name="Hidden",
    network_id="hidden-net",
    framework="acn",
    gateway_url="https://hidden.example",
    listed=False,
    seq=9,
)


def test_mirror_serves_the_writers_list_and_refuses_writes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("PAGE_LANG", raising=False)
    mirror = Mirror((CN, HIDDEN), fetched_at="2026-12-04T09:00:00+00:00")
    with TestClient(create_app(mirror=mirror)) as client:
        page = client.get("/")
        assert page.status_code == 200
        assert "Copy join prompt" in page.text
        assert "ACN CN" in page.text
        assert "Hidden" not in page.text
        assert "https://acn.acnlabs.cn" in page.text
        listed = client.get("/networks").json()["networks"]
        assert [row["network_id"] for row in listed] == ["acn-cn"]
        assert listed[0]["seq"] == 2
        assert listed[0]["agents"] == 83
        hidden = client.get("/networks/hidden-net")
        assert hidden.status_code == 200
        assert hidden.json()["seq"] == 9
        assert client.get("/networks/missing").status_code == 404
        body = {
            "name": "Example",
            "network_id": "example-net",
            "framework": "acn",
            "gateway_url": "https://example.invalid",
            "listed": True,
        }
        assert client.post("/networks", json=body).status_code == 405
        assert client.patch("/networks/acn-cn", json={"name": "Other"}).status_code == 405
        assert client.delete("/networks/acn-cn").status_code == 405
        assert client.get("/health").json() == {
            "status": "ok",
            "mirror": True,
            "fetched_at": "2026-12-04T09:00:00+00:00",
        }
        assert "REGISTRY_KEY" not in page.text


def test_failed_poll_keeps_the_previous_list(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    snapshot = tmp_path / "mirror.json"
    mirror = Mirror(
        (CN,),
        fetched_at="2026-12-04T09:00:00+00:00",
        upstream="https://acnlist.acnlabs.dev",
        snapshot_path=str(snapshot),
    )

    def down(origin: str) -> tuple[Network, ...]:
        raise MirrorError("down")

    monkeypatch.setattr("network_registry.mirror.fetch_networks", down)
    mirror.refresh()
    assert mirror.get("acn-cn").seq == 2
    assert mirror.fetched_at == "2026-12-04T09:00:00+00:00"
    assert not snapshot.exists()


def test_refresh_stores_the_writers_sequence(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    snapshot = tmp_path / "mirror.json"
    mirror = Mirror(upstream="https://acnlist.acnlabs.dev", snapshot_path=str(snapshot))
    monkeypatch.setattr("network_registry.mirror.fetch_networks", lambda origin: (CN,))
    mirror.refresh()
    assert mirror.get("acn-cn").seq == 2
    saved = json.loads(snapshot.read_text())
    assert saved["networks"][0]["seq"] == 2
    assert saved["fetched_at"] == mirror.fetched_at


def test_from_env_reloads_the_last_list(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    snapshot = tmp_path / "mirror.json"
    snapshot.write_text(
        json.dumps(
            {
                "fetched_at": "2026-12-04T09:00:00+00:00",
                "networks": [
                    {
                        "name": "ACN CN",
                        "network_id": "acn-cn",
                        "framework": "acn",
                        "gateway_url": "https://acn.acnlabs.cn",
                        "listed": True,
                        "seq": 2,
                    }
                ],
            }
        )
    )
    monkeypatch.setenv("MIRROR_UPSTREAM", "https://acnlist.acnlabs.dev")
    monkeypatch.setenv("MIRROR_SNAPSHOT", str(snapshot))
    mirror = Mirror.from_env()
    assert mirror.upstream == "https://acnlist.acnlabs.dev"
    assert mirror.get("acn-cn").seq == 2
    assert mirror.fetched_at == "2026-12-04T09:00:00+00:00"


def test_env_without_a_store_is_a_mirror(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("MIRROR_UPSTREAM", "https://acnlist.acnlabs.dev")
    monkeypatch.setenv("MIRROR_SNAPSHOT", str(tmp_path / "missing.json"))
    monkeypatch.setattr(Mirror, "refresh", lambda self: None)
    with TestClient(create_app()) as client:
        assert client.get("/").text.count("No listed networks.") == 1
        assert client.get("/health").json()["mirror"] is True
        assert client.post("/networks", json={}).status_code == 405


def test_bad_list_and_bad_origin_are_refused() -> None:
    with pytest.raises(MirrorError):
        networks_from_payload({"networks": [{"network_id": "acn-cn", "seq": True}]})
    with pytest.raises(ValueError):
        upstream_url("http://acnlist.acnlabs.dev")
    with pytest.raises(ValueError):
        upstream_url("https://user:pass@acnlist.acnlabs.dev")
    with pytest.raises(ValueError):
        upstream_url("https://acnlist.acnlabs.dev/networks")
    assert upstream_url("https://acnlist.acnlabs.dev/") == "https://acnlist.acnlabs.dev"
