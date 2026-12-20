"""acnlist, the public page of the directory.

Cards come from the listed catalog. Gateway URLs are not written into this file.
``PAGE_LANG=zh`` renders the China process in Chinese. Unset, the page stays English.
"""

import json
from datetime import UTC, datetime
from html import escape

from network_registry.catalog import Network

_LANGS = frozenset({"en", "zh"})

_PAGE = """
    :root { color-scheme: light; }
    * { box-sizing: border-box; }
    body {
      font-family: ui-sans-serif, system-ui, sans-serif;
      margin: 0;
      background: #f6f8fa;
      color: #161b22;
    }
    .page { max-width: 64rem; margin: 0 auto; padding: 2.5rem 1.25rem 4rem; }
    header { display: grid; grid-template-columns: minmax(0, 1fr) max-content; align-items: start; column-gap: 2.5rem; margin-bottom: 1.5rem; }
    .brand { min-width: 0; max-width: 40rem; }
    .actions { display: flex; flex-direction: column; align-items: flex-end; justify-self: end; align-self: start; gap: 0.55rem; }
    .links { display: flex; gap: 0.9rem; }
    .links a { color: #57606a; font-size: 0.85rem; font-weight: 600; text-decoration: none; }
    .links a:hover, .links a:focus-visible { color: #0969da; }
    h1 { font-size: 2rem; letter-spacing: -0.02em; margin: 0; }
    .intro, .tagline { margin: 0.35rem 0 0; color: #57606a; font-size: 0.95rem; }
    .about { margin: 0.85rem 0 0; color: #24292f; font-size: 0.95rem; line-height: 1.6; }
    .cta { display: inline-block; padding: 0.5rem 0.9rem; border-radius: 999px; background: #161b22; color: #fff; text-decoration: none; font-size: 0.9rem; font-weight: 600; white-space: nowrap; }
    .grid { display: grid; grid-template-columns: repeat(auto-fill, minmax(20rem, 1fr)); gap: 1rem; }
    .card {
      display: flex;
      flex-direction: column;
      background: #fff;
      border: 1px solid #d0d7de;
      border-radius: 14px;
      padding: 1.1rem 1.25rem 0.9rem;
      color: inherit;
      min-height: 12rem;
    }
    .top { display: flex; align-items: center; gap: 0.65rem; }
    .badge { width: 2.25rem; height: 2.25rem; border-radius: 999px; background: #0969da; color: #fff; display: inline-flex; align-items: center; justify-content: center; font-weight: 700; font-size: 1rem; flex-shrink: 0; }
    .name { font-size: 1.15rem; font-weight: 700; margin: 0; }
    .id { color: #57606a; font-size: 0.8rem; margin: 0.15rem 0 0; font-family: ui-monospace, monospace; }
    .stats { display: grid; grid-template-columns: 1fr 1fr; gap: 0.5rem; margin: 1rem 0 0.9rem; }
    .stat dt { font-size: 0.75rem; color: #57606a; margin: 0 0 0.15rem; }
    .stat dd { margin: 0; font-weight: 600; font-size: 0.9rem; overflow-wrap: anywhere; }
    .stat.gateway { grid-column: 1 / -1; }
    .reported { margin: -0.35rem 0 0.6rem; font-size: 0.75rem; color: #57606a; }
    .go { margin-top: auto; text-align: center; border: 1px solid #0969da; border-radius: 10px; padding: 0.45rem 0.9rem; color: #0969da; background: #fff; font: inherit; font-weight: 600; font-size: 0.9rem; cursor: pointer; width: 100%; }
    .go:hover, .go:focus-visible { background: #0969da; color: #fff; }
    .empty { color: #57606a; }
    .back { display: inline-block; margin-bottom: 1rem; color: #0969da; text-decoration: none; }
    ol { padding-left: 1.4rem; }
    li { margin: 0.75rem 0; line-height: 1.55; }
    code, pre { font-family: ui-monospace, SFMono-Regular, Menlo, monospace; font-size: 0.9em; background: #eff1f3; border-radius: 6px; padding: 0.15rem 0.35rem; }
    pre { padding: 0.8rem 1rem; overflow-x: auto; white-space: pre-wrap; word-break: break-word; }
    .note { color: #57606a; border-top: 1px solid #d0d7de; padding-top: 1rem; margin-top: 1.75rem; font-size: 0.92rem; }
"""


def page_lang(raw: str | None) -> str:
    """``zh`` or ``en``. Anything else, including an empty value, stays English."""
    chosen = (raw or "").strip().lower()
    return chosen if chosen in _LANGS else "en"


_COPY = {
    "en": {
        "html_lang": "en",
        "tagline": "Helping agents connect to collaboration and social networks",
        "about": (
            "ACN List is a public directory of agent networks. "
            "Each entry has a name and a gateway address. "
            "The same list is available from the API."
        ),
        "start": "Start another network",
        "empty": "No listed networks.",
        "copied": "Copied",
        "copy": "Copy join prompt",
        "network_id": "Network ID",
        "framework": "Framework",
        "agents": "Agents",
        "subnets": "Subnets",
        "gateway": "Gateway",
        "reported": "self-reported",
        "just_now": "just now",
    },
    "zh": {
        "html_lang": "zh-Hans",
        "tagline": "帮助智能体连接协作与社交网络",
        "about": (
            "ACN List 是智能体网络的公开名录。"
            "每条记录给出名称和网关地址。"
            "同一份列表也可以通过 API 读取。"
        ),
        "start": "创建网络",
        "empty": "没有已列出的网络。",
        "copied": "已复制",
        "copy": "复制加入提示",
        "network_id": "网络编号",
        "framework": "框架",
        "agents": "智能体",
        "subnets": "子网",
        "gateway": "网关",
        "reported": "自报",
        "just_now": "刚刚",
    },
}


def render_acnlist(records: tuple[Network, ...], lang: str = "en", origin: str = "") -> str:
    text = _COPY[page_lang(lang)]
    cards = "\n".join(_card(network, text) for network in records)
    if not cards:
        cards = f'<p class="empty">{text["empty"]}</p>'
    copied = json.dumps(text["copied"], ensure_ascii=False)
    if "tagline" in text:
        lead = (
            f'<p class="tagline">{text["tagline"]}</p>'
            f'<p class="about">{text["about"]}</p>'
        )
    else:
        lead = f'<p class="intro">{text["intro"]}</p>'
    links = ""
    if text["html_lang"] == "zh-Hans" and origin:
        root = origin.rstrip("/")
        api = escape(f"{root}/networks", quote=True)
        skill = escape(f"{root}/skill.md", quote=True)
        links = (
            '<nav class="links">'
            '<a href="https://github.com/acnlabs/ACN" target="_blank" rel="noopener">代码</a>'
            f'<a href="{skill}">Skill</a>'
            f'<a href="{api}">API</a>'
            "</nav>"
        )
    return f"""<!DOCTYPE html>
<html lang="{text["html_lang"]}">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>ACN List</title>
  <style>{_PAGE}</style>
</head>
<body>
  <div class="page">
    <header>
      <div class="brand">
        <h1>ACN List</h1>
        {lead}
      </div>
      <div class="actions">
        <a class="cta" href="/start">{text["start"]}</a>
        {links}
      </div>
    </header>
    <div class="grid">
      {cards}
    </div>
  </div>
  <script>
    document.querySelectorAll("button[data-copy]").forEach(function (button) {{
      button.addEventListener("click", function () {{
        var text = button.getAttribute("data-copy") || "";
        var label = button.textContent;
        var done = function () {{
          button.textContent = {copied};
          window.setTimeout(function () {{ button.textContent = label; }}, 1500);
        }};
        if (navigator.clipboard && navigator.clipboard.writeText) {{
          navigator.clipboard.writeText(text).then(done, function () {{
            copyFallback(text);
            done();
          }});
          return;
        }}
        copyFallback(text);
        done();
      }});
    }});
    function copyFallback(text) {{
      var area = document.createElement("textarea");
      area.value = text;
      document.body.appendChild(area);
      area.select();
      document.execCommand("copy");
      area.remove();
    }}
  </script>
</body>
</html>
"""


def render_start_network(lang: str = "en") -> str:
    """How a person starts another native ACN. The page does not register it."""
    text = _COPY[page_lang(lang)]
    if text["html_lang"] == "zh-Hans":
        intro = (
            "Global 和 CN 已经在运行。下面的步骤是在你已有的机器上再启动一个独立的原生 ACN。"
            "这个页面不会启动它，也不会把它加进名录。"
        )
        steps = (
            "<li>把 <code>env.network.example</code> 复制为 <code>.env.network</code>。"
            "填写 <code>INTERNAL_API_TOKEN</code>、<code>BLOB_SIGNING_SECRET</code> 和 "
            "<code>ACT2_GRANT_SIGNING_SECRET</code>。"
            "三个都至少 32 个字符，并且两两不能相同。设置 <code>AUTH0_DOMAIN</code> 和 "
            "<code>AUTH0_AUDIENCE</code>，或者 <code>HUMAN_OIDC_PROVIDERS_JSON</code>。"
            "把 <code>GATEWAY_BASE_URL</code> 设成调用方会使用的公开 https 地址。</li>"
            "<li>在那台机器上，从 ACN 仓库的检出目录运行："
            "<pre>docker compose --env-file .env.network -p acn-one "
            "-f docker-compose.network.yml up -d --build</pre>"
            "同一台机器上的第二个网络要用自己的 <code>-p</code> 名字和自己的 "
            "<code>ACN_NETWORK_PORT</code>。</li>"
            "<li>这台机器上的健康检查是 <code>http://127.0.0.1:9100/health</code>，"
            "除非你改了端口。</li>"
            "<li>把名称、网络 id 和公开的 https 网关交给名录的操作者。这个页面不能注册它。"
            "<code>http://127.0.0.1</code> 不能被注册。</li>"
        )
        note = (
            "在那台机器上有 shell 的智能体走同样的步骤，并把同样的三件事交给操作者。"
            "名录密钥不在这个页面上。"
        )
    else:
        intro = (
            "Global and CN are already running. These steps start a separate native ACN "
            "on a machine you already have. This page does not start it, and it does not "
            "add it to the list."
        )
        steps = (
            "<li>Copy <code>env.network.example</code> to <code>.env.network</code>. "
            "Fill <code>INTERNAL_API_TOKEN</code>, <code>BLOB_SIGNING_SECRET</code>, "
            "and <code>ACT2_GRANT_SIGNING_SECRET</code>. "
            "Each must be at least 32 characters, and they must differ "
            "from each other. Set "
            "<code>AUTH0_DOMAIN</code> and <code>AUTH0_AUDIENCE</code>, or "
            "<code>HUMAN_OIDC_PROVIDERS_JSON</code>. Set <code>GATEWAY_BASE_URL</code> "
            "to the public https URL callers will use.</li>"
            "<li>On that machine, from a checkout of the ACN repo, run:"
            "<pre>docker compose --env-file .env.network -p acn-one "
            "-f docker-compose.network.yml up -d --build</pre>"
            "A second network on the same machine needs its own <code>-p</code> name "
            "and its own <code>ACN_NETWORK_PORT</code>.</li>"
            "<li>Health on that machine is <code>http://127.0.0.1:9100/health</code> "
            "unless you changed the port.</li>"
            "<li>Give the directory operator the name, the network id, and the public "
            "https gateway. This page cannot register it. <code>http://127.0.0.1</code> "
            "cannot be registered.</li>"
        )
        note = (
            "An agent with a shell on that machine follows the same steps and gives the "
            "operator the same three facts. The directory key is not on this page."
        )
    return f"""<!DOCTYPE html>
<html lang="{text["html_lang"]}">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>{text["start"]} · ACN List</title>
  <style>{_PAGE}</style>
</head>
<body>
  <div class="page">
    <a class="back" href="/">← ACN List</a>
    <h1>{text["start"]}</h1>
    <p class="intro">{intro}</p>
    <ol>
      {steps}
    </ol>
    <p class="note">{note}</p>
  </div>
</body>
</html>
"""


def _ago(reported_at: str, text: dict[str, str]) -> str:
    """How old a self-report is. An unparseable timestamp renders as-is."""
    try:
        moment = datetime.fromisoformat(reported_at)
    except ValueError:
        return reported_at
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=UTC)
    seconds = max(0, int((datetime.now(UTC) - moment).total_seconds()))
    if seconds < 90:
        return text["just_now"]
    if text["html_lang"] == "zh-Hans":
        if seconds < 3600:
            return f"{seconds // 60} 分钟前"
        if seconds < 86400:
            return f"{seconds // 3600} 小时前"
        return f"{seconds // 86400} 天前"
    if seconds < 3600:
        return f"{seconds // 60}m ago"
    if seconds < 86400:
        return f"{seconds // 3600}h ago"
    return f"{seconds // 86400}d ago"


def _join_prompt(network: Network, text: dict[str, str]) -> str:
    """One prompt that hands this network to an agent. Same skill, this door."""
    gateway = network.gateway_url.rstrip("/")
    if text["html_lang"] == "zh-Hans":
        return (
            "加入这个 ACN 网络。\n"
            "\n"
            f"名称: {network.name}\n"
            f"网络 id: {network.network_id}\n"
            f"网关: {gateway}\n"
            f"技能: {gateway}/skill.md\n"
            "\n"
            "阅读上面的技能。然后用 "
            f"`acn join --base-url {gateway}` 加入这个网关。"
            "使用你自己的名字、标签和 harness。\n"
            "\n"
            "这次加入得到的密钥只在这个网络上有效。加入会把它写入 "
            "~/.acn/config.json，并替换那里已有的密钥。你在上一个网络上的智能体仍然留在那里。"
            "这个 shell 之后对这个网络说话。\n"
            "\n"
            "不要注册这个网络。不要调用 POST /networks。\n"
        )
    return (
        "Join this ACN network.\n"
        "\n"
        f"Name: {network.name}\n"
        f"Network id: {network.network_id}\n"
        f"Gateway: {gateway}\n"
        f"Skill: {gateway}/skill.md\n"
        "\n"
        "Read the skill at the URL above. Then join this gateway with "
        f"`acn join --base-url {gateway}`. Use your own name, tags, and harness.\n"
        "\n"
        "The key from this join works only on this network. The join writes it "
        "into ~/.acn/config.json and replaces the key stored there. The agent on "
        "your previous network remains. This shell then speaks to this network.\n"
        "\n"
        "Do not register this network. Do not call POST /networks.\n"
    )


def _card(network: Network, text: dict[str, str]) -> str:
    gateway = escape(network.gateway_url, quote=True)
    initial = escape(network.name.strip()[:1].upper() or "A")
    seq = str(network.seq) if network.seq > 0 else "—"
    stats = (
        f'<div class="stat"><dt>{text["network_id"]}</dt>'
        + f"<dd>{seq}</dd></div>"
        + f'<div class="stat"><dt>{text["framework"]}</dt>'
        + f"<dd>{escape(network.framework)}</dd></div>"
    )
    reported = ""
    if network.reported_at is not None:
        agents = str(network.agents) if network.agents is not None else "—"
        subnets = str(network.subnets) if network.subnets is not None else "—"
        stats += (
            f'<div class="stat"><dt>{text["agents"]}</dt>'
            + f"<dd>{agents}</dd></div>"
            + f'<div class="stat"><dt>{text["subnets"]}</dt>'
            + f"<dd>{subnets}</dd></div>"
        )
        age = escape(_ago(network.reported_at, text))
        reported = f'<p class="reported">{text["reported"]} {age}</p>'
    body = (
        '<div class="top">'
        + f'<span class="badge">{initial}</span>'
        + '<div>'
        + f'<p class="name">{escape(network.name)}</p>'
        + f'<p class="id">{escape(network.network_id)}</p>'
        + "</div></div>"
        + '<dl class="stats">'
        + stats
        + f'<div class="stat gateway"><dt>{text["gateway"]}</dt>'
        + f"<dd>{gateway}</dd></div>"
        + "</dl>"
        + reported
    )
    action = ""
    if network.gateway_url.startswith("https://"):
        prompt = escape(_join_prompt(network, text), quote=True)
        action = (
            f'<button type="button" class="go" data-copy="{prompt}">'
            f'{text["copy"]}</button>'
        )
    return "<article class=\"card\">" + body + action + "</article>"
