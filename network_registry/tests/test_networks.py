"""The directory lists the two hosted networks and does not join the ACN server."""

from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from network_registry.app import create_app, page_origin
from network_registry.catalog import Network, get_network, listed_networks
from network_registry.page import render_acnlist
from network_registry.store import Store
from starlette.requests import Request

REPO = Path(__file__).resolve().parents[2]
KEY = "test-registry-key"


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.delenv("PAGE_LANG", raising=False)
    monkeypatch.setenv("REGISTRY_KEY", KEY)
    application = create_app(Store(tmp_path / "registry.db"))
    with TestClient(application) as test_client:
        yield test_client


def _register(**overrides: object) -> dict[str, object]:
    body = {
        "name": "Example",
        "network_id": "example-net",
        "framework": "acn",
        "gateway_url": "https://example.invalid",
        "listed": True,
    }
    body.update(overrides)
    return body


def test_acnlist_shows_the_listed_networks(client: TestClient) -> None:
    response = client.get("/")
    assert response.status_code == 200
    assert "text/html" in response.headers["content-type"]
    body = response.text
    assert "ACN List" in body
    assert "ACN Global" in body
    assert "acn-global" in body
    assert "https://api.acnlabs.dev" in body
    assert "ACN CN" in body
    assert "acn-cn" in body
    assert "https://acn.acnlabs.cn" in body
    assert "Network ID" in body
    assert ">Skill</a>" not in body


def test_english_page_leads_with_a_tagline() -> None:
    html = render_acnlist(())
    assert '<p class="tagline">Helping agents connect to collaboration and social networks</p>' in html
    assert "ACN List is a public directory of agent networks." in html
    assert "Each entry has a name and a gateway address." in html
    assert "The same list is available from the API." in html
    assert "This page does not carry the call" not in html


def test_acnlist_omits_unlisted_and_escapes_names() -> None:
    hidden = Network(
        name="Private",
        network_id="private-net",
        framework="acn",
        gateway_url="https://example.invalid",
        listed=False,
    )
    messy = Network(
        name='<script>alert("x")</script>',
        network_id="messy",
        framework="acn",
        gateway_url="https://example.invalid/a?b=1&c=2",
        listed=True,
    )
    html = render_acnlist(listed_networks((messy, hidden)))
    assert "private-net" not in html
    assert "<script>alert" not in html
    assert "&lt;script&gt;" in html
    assert "https://example.invalid/a?b=1&amp;c=2" in html
    assert "<a class=\"card\"" not in html
    assert "Open gateway" not in html
    assert "Copy join prompt" in html
    assert "https://example.invalid/a?b=1&amp;c=2/skill.md" in html
    assert "REGISTRY_KEY" not in html


def test_https_card_copies_one_join_prompt() -> None:
    html = render_acnlist(
        (
            Network(
                name="ACN Global",
                network_id="acn-global",
                framework="acn",
                gateway_url="https://api.acnlabs.dev/",
                listed=True,
                seq=1,
            ),
        )
    )
    assert "Copy join prompt" in html
    assert "https://api.acnlabs.dev/skill.md" in html
    assert "acn join --base-url https://api.acnlabs.dev" in html
    assert "~/.acn/config.json" in html
    assert "POST /networks" in html
    assert "https://api.acnlabs.dev//skill.md" not in html
    assert "<a class=\"card\"" not in html


def test_http_card_has_no_join_prompt() -> None:
    html = render_acnlist(
        (
            Network(
                name="Local",
                network_id="local-net",
                framework="acn",
                gateway_url="http://127.0.0.1:9100",
                listed=True,
            ),
        )
    )
    assert "http://127.0.0.1:9100" in html
    assert "Copy join prompt" not in html
    assert 'data-copy="' not in html


def test_health(client: TestClient) -> None:
    response = client.get("/health")
    assert response.status_code == 200
    assert response.json() == {"status": "ok"}


def test_public_list_is_global_and_cn(client: TestClient) -> None:
    response = client.get("/networks")
    assert response.status_code == 200
    assert response.json() == {
        "networks": [
            {
                "name": "ACN Global",
                "network_id": "acn-global",
                "framework": "acn",
                "gateway_url": "https://api.acnlabs.dev",
                "listed": True,
                "seq": 1,
            },
            {
                "name": "ACN CN",
                "network_id": "acn-cn",
                "framework": "acn",
                "gateway_url": "https://acn.acnlabs.cn",
                "listed": True,
                "seq": 2,
            },
        ]
    }


def test_seq_is_assigned_in_registration_order(client: TestClient) -> None:
    response = client.post(
        "/networks",
        headers={"Authorization": f"Bearer {KEY}"},
        json=_register(),
    )
    assert response.status_code == 201
    assert response.json()["seq"] == 3
    assert client.get("/networks/example-net").json()["seq"] == 3


def test_existing_database_gets_seq_backfilled(tmp_path, monkeypatch) -> None:
    import sqlite3

    path = tmp_path / "old.db"
    conn = sqlite3.connect(path)
    conn.execute(
        "CREATE TABLE networks (network_id TEXT PRIMARY KEY, name TEXT NOT NULL, "
        "framework TEXT NOT NULL, gateway_url TEXT NOT NULL, listed INTEGER NOT NULL)"
    )
    conn.execute(
        "INSERT INTO networks VALUES ('acn-global', 'ACN Global', 'acn', 'https://api.acnlabs.dev', 1)"
    )
    conn.execute(
        "INSERT INTO networks VALUES ('acn-cn', 'ACN CN', 'acn', 'https://acn.acnlabs.cn', 1)"
    )
    conn.commit()
    conn.close()

    monkeypatch.setenv("REGISTRY_KEY", KEY)
    with TestClient(create_app(Store(path))) as test_client:
        networks = test_client.get("/networks").json()["networks"]
    assert [row["seq"] for row in networks] == [1, 2]


def test_known_id_returns_its_gateway(client: TestClient) -> None:
    response = client.get("/networks/acn-cn")
    assert response.status_code == 200
    body = response.json()
    assert body["network_id"] == "acn-cn"
    assert body["gateway_url"] == "https://acn.acnlabs.cn"


def test_unknown_id_is_not_found(client: TestClient) -> None:
    response = client.get("/networks/does-not-exist")
    assert response.status_code == 404


def test_unlisted_record_stays_off_the_public_list() -> None:
    hidden = Network(
        name="Private",
        network_id="private-net",
        framework="acn",
        gateway_url="https://example.invalid",
        listed=False,
    )
    records = listed_networks() + (hidden,)
    assert hidden not in listed_networks(records)
    assert get_network("private-net", records) == hidden


def test_register_adds_a_listed_network(client: TestClient) -> None:
    response = client.post(
        "/networks",
        headers={"Authorization": f"Bearer {KEY}"},
        json=_register(),
    )
    assert response.status_code == 201
    assert response.json()["network_id"] == "example-net"
    listed = client.get("/networks").json()["networks"]
    assert listed[-1]["gateway_url"] == "https://example.invalid"
    assert "example-net" in client.get("/").text


def test_register_keeps_an_unlisted_network_off_the_page(client: TestClient) -> None:
    response = client.post(
        "/networks",
        headers={"Authorization": f"Bearer {KEY}"},
        json=_register(network_id="quiet-net", listed=False),
    )
    assert response.status_code == 201
    assert "quiet-net" not in client.get("/networks").text
    assert "quiet-net" not in client.get("/").text
    found = client.get("/networks/quiet-net")
    assert found.status_code == 200
    assert found.json()["listed"] is False


def test_register_rejects_a_duplicate_id(client: TestClient) -> None:
    response = client.post(
        "/networks",
        headers={"Authorization": f"Bearer {KEY}"},
        json=_register(network_id="acn-global", name="Other"),
    )
    assert response.status_code == 409
    assert client.get("/networks/acn-global").json()["name"] == "ACN Global"


def test_register_rejects_a_bad_key(client: TestClient) -> None:
    missing = client.post("/networks", json=_register())
    wrong = client.post(
        "/networks",
        headers={"Authorization": "Bearer no"},
        json=_register(),
    )
    assert missing.status_code == 401
    assert wrong.status_code == 401
    assert "example-net" not in client.get("/networks").text


def test_register_rejects_a_bad_record(client: TestClient) -> None:
    response = client.post(
        "/networks",
        headers={"Authorization": f"Bearer {KEY}"},
        json=_register(network_id="public", gateway_url="http://example.invalid"),
    )
    assert response.status_code == 422


def _auth() -> dict[str, str]:
    return {"Authorization": f"Bearer {KEY}"}


def test_patch_changes_fields_but_never_id_or_seq(client: TestClient) -> None:
    client.post("/networks", headers=_auth(), json=_register())
    response = client.patch(
        "/networks/example-net",
        headers=_auth(),
        json={"name": "Renamed", "listed": False, "gateway_url": "https://moved.example"},
    )
    assert response.status_code == 200
    body = response.json()
    assert body["name"] == "Renamed"
    assert body["gateway_url"] == "https://moved.example"
    assert body["listed"] is False
    assert body["network_id"] == "example-net"
    assert body["seq"] == 3
    assert "example-net" not in client.get("/networks").text
    assert client.get("/networks/example-net").json()["seq"] == 3


def test_patch_requires_the_key(client: TestClient) -> None:
    client.post("/networks", headers=_auth(), json=_register())
    missing = client.patch("/networks/example-net", json={"name": "Nope"})
    wrong = client.patch(
        "/networks/example-net",
        headers={"Authorization": "Bearer no"},
        json={"name": "Nope"},
    )
    assert missing.status_code == 401
    assert wrong.status_code == 401
    assert client.get("/networks/example-net").json()["name"] == "Example"


def test_patch_unknown_id_is_not_found(client: TestClient) -> None:
    response = client.patch(
        "/networks/does-not-exist", headers=_auth(), json={"name": "Nope"}
    )
    assert response.status_code == 404


def test_patch_rejects_empty_and_bad_changes(client: TestClient) -> None:
    client.post("/networks", headers=_auth(), json=_register())
    empty = client.patch("/networks/example-net", headers=_auth(), json={})
    bad_gateway = client.patch(
        "/networks/example-net", headers=_auth(), json={"gateway_url": "http://x.invalid"}
    )
    extra = client.patch(
        "/networks/example-net", headers=_auth(), json={"seq": 9}
    )
    assert empty.status_code == 422
    assert bad_gateway.status_code == 422
    assert extra.status_code == 422
    assert client.get("/networks/example-net").json()["seq"] == 3


def test_delete_removes_a_network_without_renumbering(client: TestClient) -> None:
    client.post("/networks", headers=_auth(), json=_register())
    removed = client.delete("/networks/example-net", headers=_auth())
    assert removed.status_code == 204
    assert client.get("/networks/example-net").status_code == 404
    remaining = client.get("/networks").json()["networks"]
    assert [row["seq"] for row in remaining] == [1, 2]
    again = client.delete("/networks/example-net", headers=_auth())
    assert again.status_code == 404


def test_delete_requires_the_key(client: TestClient) -> None:
    missing = client.delete("/networks/acn-cn")
    wrong = client.delete("/networks/acn-cn", headers={"Authorization": "Bearer no"})
    assert missing.status_code == 401
    assert wrong.status_code == 401
    assert client.get("/networks/acn-cn").status_code == 200


def test_seeded_network_returns_after_delete_and_restart(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("REGISTRY_KEY", KEY)
    path = tmp_path / "registry.db"
    with TestClient(create_app(Store(path))) as first:
        assert first.delete("/networks/acn-cn", headers=_auth()).status_code == 204
        assert "acn-cn" not in first.get("/networks").text
    with TestClient(create_app(Store(path))) as second:
        networks = second.get("/networks").json()["networks"]
    assert [row["network_id"] for row in networks] == ["acn-global", "acn-cn"]
    assert [row["seq"] for row in networks] == [1, 2]


def test_stats_stay_absent_until_reported(client: TestClient) -> None:
    networks = client.get("/networks").json()["networks"]
    assert all("agents" not in row for row in networks)
    assert "Agents" not in client.get("/").text


def test_reported_stats_show_on_the_api_and_the_card(client: TestClient) -> None:
    response = client.patch(
        "/networks/acn-global",
        headers=_auth(),
        json={"agents": 128, "subnets": 9, "reported_at": "2026-11-28T12:00:00+00:00"},
    )
    assert response.status_code == 200
    body = response.json()
    assert body["agents"] == 128
    assert body["subnets"] == 9
    assert body["reported_at"] == "2026-11-28T12:00:00+00:00"
    assert body["seq"] == 1
    page = client.get("/").text
    assert "<dt>Agents</dt>" in page
    assert "<dd>128</dd>" in page
    assert "<dt>Subnets</dt>" in page
    assert "<dd>9</dd>" in page
    assert "self-reported" in page
    # The network that has not reported stays without stats.
    cn = client.get("/networks/acn-cn").json()
    assert "agents" not in cn


def test_patch_rejects_bad_stats(client: TestClient) -> None:
    negative = client.patch(
        "/networks/acn-global", headers=_auth(), json={"agents": -1}
    )
    bad_date = client.patch(
        "/networks/acn-global", headers=_auth(), json={"reported_at": "soon"}
    )
    assert negative.status_code == 422
    assert bad_date.status_code == 422
    assert "agents" not in client.get("/networks/acn-global").json()


def test_stats_survive_a_text_correction(client: TestClient) -> None:
    client.patch(
        "/networks/acn-cn",
        headers=_auth(),
        json={"agents": 7, "subnets": 2, "reported_at": "2026-11-28T12:00:00+00:00"},
    )
    client.patch("/networks/acn-cn", headers=_auth(), json={"name": "ACN China"})
    body = client.get("/networks/acn-cn").json()
    assert body["name"] == "ACN China"
    assert body["agents"] == 7


def test_existing_database_gets_stats_columns(tmp_path, monkeypatch) -> None:
    import sqlite3

    path = tmp_path / "old.db"
    conn = sqlite3.connect(path)
    conn.execute(
        "CREATE TABLE networks (network_id TEXT PRIMARY KEY, name TEXT NOT NULL, "
        "framework TEXT NOT NULL, gateway_url TEXT NOT NULL, listed INTEGER NOT NULL, seq INTEGER)"
    )
    conn.execute(
        "INSERT INTO networks VALUES ('acn-global', 'ACN Global', 'acn', 'https://api.acnlabs.dev', 1, 1)"
    )
    conn.commit()
    conn.close()

    monkeypatch.setenv("REGISTRY_KEY", KEY)
    with TestClient(create_app(Store(path))) as test_client:
        response = test_client.patch(
            "/networks/acn-global",
            headers=_auth(),
            json={"agents": 3, "subnets": 1, "reported_at": "2026-11-28T12:00:00+00:00"},
        )
    assert response.status_code == 200
    assert response.json()["agents"] == 3


def test_unparseable_report_time_renders_as_text() -> None:
    odd = Network(
        name="Odd",
        network_id="odd-net",
        framework="acn",
        gateway_url="https://example.invalid",
        listed=True,
        seq=5,
        agents=4,
        subnets=1,
        reported_at="<b>yesterday</b>",
    )
    html = render_acnlist((odd,))
    assert "self-reported" in html
    assert "&lt;b&gt;yesterday&lt;/b&gt;" in html
    assert "<dd>4</dd>" in html


def test_directory_is_not_part_of_the_acn_server() -> None:
    api = (REPO / "acn" / "api.py").read_text()
    dockerfile = (REPO / "Dockerfile").read_text()
    compose = (REPO / "docker-compose.yml").read_text()
    assert "network_registry" not in api
    assert "acn.api:app" in dockerfile
    assert "network_registry" not in dockerfile
    assert "network_registry" not in compose


def _origin_request(host: str, scheme: str = "http") -> Request:
    return Request(
        {
            "type": "http",
            "http_version": "1.1",
            "method": "GET",
            "scheme": scheme,
            "path": "/",
            "raw_path": b"/",
            "query_string": b"",
            "headers": [],
            "client": ("127.0.0.1", 123),
            "server": (host, 80 if scheme == "http" else 443),
            "root_path": "",
        }
    )


def test_public_page_origin_is_https() -> None:
    assert page_origin(_origin_request("acnlist.acnlabs.cn")) == "https://acnlist.acnlabs.cn"
    assert page_origin(_origin_request("testserver")) == "http://testserver"


def test_chinese_page_keeps_names_commands_and_urls(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("PAGE_LANG", "zh")
    monkeypatch.setenv("REGISTRY_KEY", KEY)
    with TestClient(create_app(Store(tmp_path / "registry.db"))) as client:
        page = client.get("/")
        start = client.get("/start")
        listed = client.get("/networks").json()["networks"]
        skill = client.get("/skill.md")
        api = client.get("/networks")
    body = page.text
    assert page.status_code == 200
    assert 'lang="zh-Hans"' in body
    assert '<p class="tagline">帮助智能体连接协作与社交网络</p>' in body
    assert "ACN List 是智能体网络的公开名录。" in body
    assert "每条记录给出名称和网关地址。" in body
    assert "可以直接用来连接你的智能体" not in body
    assert "同一份列表也可以通过 API 读取。" in body
    assert "把网关交给你的智能体" not in body
    assert "grid-template-columns: minmax(0, 1fr) max-content" in body
    assert '<div class="brand">' in body
    assert '<div class="actions">' in body
    assert "不转发调用" not in body
    assert "复制加入提示" in body
    assert "已复制" in body
    assert "创建网络" in body
    assert 'href="https://github.com/acnlabs/ACN"' in body
    assert 'target="_blank"' in body
    assert ">代码</a>" in body
    assert 'href="http://testserver/skill.md"' in body
    assert ">Skill</a>" in body
    assert skill.status_code == 200
    assert "acn join" in skill.text
    assert api.status_code == 200
    assert 'href="http://testserver/networks"' in body
    assert ">API</a>" in body
    assert "Copy join prompt" not in body
    assert "ACN Global" in body
    assert "ACN CN" in body
    assert "acn join --base-url https://api.acnlabs.dev" in body
    assert "https://api.acnlabs.dev/skill.md" in body
    assert "Join this ACN network" not in body
    assert "POST /networks" in body
    assert "REGISTRY_KEY" not in body
    assert start.status_code == 200
    assert "<title>创建网络 · ACN List</title>" in start.text
    assert "创建网络" in start.text
    assert "docker compose --env-file .env.network -p acn-one" in start.text
    assert "ACT2_GRANT_SIGNING_SECRET" in start.text
    assert "BLOB_SIGNING_SECRET" in start.text
    assert "INTERNAL_API_TOKEN" in start.text
    assert "REGISTRY_KEY" not in start.text
    assert listed[0]["name"] == "ACN Global"


def test_unknown_page_lang_stays_english(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("PAGE_LANG", "fr")
    monkeypatch.setenv("REGISTRY_KEY", KEY)
    with TestClient(create_app(Store(tmp_path / "registry.db"))) as client:
        body = client.get("/").text
    assert "Copy join prompt" in body
    assert 'lang="en"' in body
    assert "复制加入提示" not in body


def test_chinese_card_does_not_translate_a_registered_name() -> None:
    html = render_acnlist(
        (
            Network(
                name="ACN CN",
                network_id="acn-cn",
                framework="acn",
                gateway_url="https://acn.acnlabs.cn",
                listed=True,
                seq=2,
                agents=4,
                subnets=1,
                reported_at="<b>yesterday</b>",
            ),
        ),
        lang="zh",
    )
    assert "ACN CN" in html
    assert "<dt>智能体</dt>" in html
    assert "自报" in html
    assert "&lt;b&gt;yesterday&lt;/b&gt;" in html
    assert "self-reported" not in html


def test_start_steps_are_the_same_for_people_and_agents(client: TestClient) -> None:
    command = (
        "docker compose --env-file .env.network -p acn-one "
        "-f docker-compose.network.yml up -d --build"
    )
    page = client.get("/start")
    assert page.status_code == 200
    assert "text/html" in page.headers["content-type"]
    assert "<title>Start another network · ACN List</title>" in page.text
    assert command in page.text
    assert "ACT2_GRANT_SIGNING_SECRET" in page.text
    assert "REGISTRY_KEY" not in page.text
    assert "<form" not in page.text
    home = client.get("/")
    assert 'href="/start"' in home.text
    skill = (REPO / "skills" / "acn" / "SKILL.md").read_text()
    assert command in skill
    assert "ACT2_GRANT_SIGNING_SECRET" in skill
    assert "REGISTRY_KEY" not in skill
    assert 'version: "1.0.22"' in skill
    assert "https://acnlist.acnlabs.dev/networks/acn-cn" in skill


def test_native_network_compose_is_its_own_acn() -> None:
    compose = (REPO / "docker-compose.network.yml").read_text()
    example = (REPO / "env.network.example").read_text()
    ignore = (REPO / ".gitignore").read_text()
    assert "network_registry" not in compose
    assert "container_name:" not in compose
    assert "build: ." in compose
    assert "DATABASE_URL: \"\"" in compose
    assert "redis://redis:6379/0" in compose
    assert "${ACN_NETWORK_PORT:-9100}:8000" in compose
    assert "api.acnlabs.dev" not in example
    assert "acn.acnlabs.cn" not in example
    assert "REGISTRY_KEY" not in example
    assert ".env.network" in ignore
