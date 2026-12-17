# Social Agent 并入核心迁移方案

状态：待确认。确认前不改生产代码，不跑测试，不删目录。

日期：2026-12-16。按审核后的新切法重写。

本文把多租户、社交记忆、权限收进 `acn/core/social/`。个人记忆留在 agent 实例。`social_entry.py` 收成 `acn join` 的内置步骤，并在 join 流程里增加「登记 agent、不建主体」。镜像和 wheel 只在最后的代码阶段纳入这套模块。

这取代《Social Agent 多租户设计》第 5 节里「多租户不进 core、skill 脚本是唯一入口」的放置决定。键仍然是 `agent_id × subject`。`agent_id` 复用现有 UUID。`agents` 表不加列，agent 实体不加 `tenant` 或 `social_agent` 字段。人侧会话原文仍在 Interfaze 网关。组织成员角色（`acn org members add --role`）与按主体授予的角色仍是两套。

## 新切法

| 块 | 去向 |
|---|---|
| 多租户：键、解析、隔离、生命周期 | `acn/core/social/multi_tenant/` |
| 社交记忆：现有 `memory/` 的 `fact` / `episode`，按 `TenantKey` 分片 | `acn/core/social/memory/`，调用时绑在同一把 `TenantKey` 和同一个 `TenantDirectory` 上 |
| 权限 | `acn/core/social/permissions/`。检查只在核心做，拦住跨 agent 访问 |
| 个人记忆：agent 自己的成长史、自传 | 正式做，降为可选项。仓库根 `personal_memory/`。默认不安装，由需要的 agent 主动启用。留在实例。不进 core。ACN 核心链路不依赖它 |
| 入网 | `join_agent` 在写完 agent 之后显式登记房东，不创建主体 |

决定：`personal_memory` 个人记忆模块正式做，但降级为可选项。默认不安装。文档写明由需要的 agent 主动启用。ACN 核心链路不导入它，join、社交记忆和权限都不依赖它。

称呼：社交记忆是独立名词，指核心里按 `TenantKey` 分片的 `fact` 与 `episode`。不并进 Grok、Muse、dots 所用的 memory 总称。实例上的自传仍是可选项，目录名暂仍为 `personal_memory`，本次不改目录，阶段 A 到 D 不因此执行。

模块已经落在仓库根 `personal_memory/`：接口是 `PersonalMemory.write` / `read` / `forget`，键只有这个 agent 自己的 UUID，种类是 `autobiography` 和 `growth`。它不导入 `social_agent`。`social_agent/memory/` 整包仍是社交记忆（`fact` 是对这个主体的稳定认知，`episode` 是一条事件），随本方案进核心。两边不读不写对方。核心合并不搬 `personal_memory/`，也不在 `acn/core/social/` 里再造一份自传，也不把它打进默认镜像。

## 现状

| 位置 | 现在 |
|---|---|
| `social_agent/` | 仓库根，与 `skills/`、`clients/` 平级。`Dockerfile` 只 `COPY acn/`，不拷贝本目录。`packages = ["acn"]` |
| `skills/acn/scripts/social_entry.py` | 随 `COPY skills/` 进入镜像。`core join` 只打印 `acn join`，不调用 `join_agent`，也不写目录 |
| core | `acn/core/entities/`、`acn/core/interfaces/`。服务在 `acn/services/` |
| agent | `Agent.agent_id` 为 `str(uuid4())`。在线状态是 Redis `acn:agents:{id}:alive` |
| 入网 | CLI `clients/cli/src/commands/join.ts` 只 `POST /agents/join`。服务端 `AgentService.join_agent` 写 agent 并 `set_alive`。公开 join 与 `join_agent_internal` 都进入 `_join_agent_impl`，再调用 `join_agent` |
| 目录 | `TenantDirectory` 只有 `get`、`require_active`、`join`、`leave`。没有房东行。任意 UUID 都可以作为 `TenantKey.agent_id` 直接 `join` 主体 |

`AgentService.__init__` 只收 `agent_repository` 和可选的 `payment_discovery`。`webhook_service`、`follow_service` 在构造之后挂上，为 `None` 时调用处跳过。social 步骤沿用这个挂法。

## 1. 多租户

落点：

```text
acn/core/social/
  __init__.py
  multi_tenant/     key、resolve、isolation、lifecycle、errors
  memory/           社交记忆
  permissions/
  persistence/      协议、内存、SQLite。不写 agents 表，不进 Postgres
```

`multi_tenant` 不读取 `Agent` 实体，也不访问 agent 仓库。它只校验 `agent_id` 是 UUID 字符串。和 agent 模型的结合点是：`join_agent` 成功保存之后，用刚生成的那个 UUID 调用 `register_landlord`。

`TenantDirectory` 增加两个动作，签名固定为：

```text
register_landlord(agent_id: str) -> str
landlord_registered(agent_id: str) -> bool
```

`register_landlord` 只写下这个房东。不创建 `Subject`，不写 `chat_id`，不写成员行。重复登记同一个 `agent_id` 保持已登记，不新开主体。

`join` 在原有规则之前先查房东。未登记则 `MembershipError`，不写成员。已登记之后，人仍要 `chat_id`，对方 agent 仍用 `from_agent`，房东仍不能把自己收成 agent 主体。`chat_id` 仍不进键。

存储协议增加房东的读和写。内存实现和 `SqliteSocialAgentStore` 各做一份。不加 Alembic 修订，不改 `AgentModel` 列。

`self.social` 在构造时为 `None`，由 lifespan 赋值为 `TenantDirectory(store)`。为 `None` 时 `join_agent` 不调用登记，返回值、审计、claim URL、alive 与现在一致。

`register_agent`（平台代注册）不登记。公开 `POST /agents/join` 和内部 `join_agent_internal` 都会登记，因为两者都调用 `join_agent`。

## 2. 社交记忆

现有 `MemoryStore`、`MemoryKind.FACT`、`MemoryKind.EPISODE`、`MEMORY_WRITE_ACTION` 原样移到 `acn/core/social/memory/`。

绑定保持现在的调用方式：`remember` / `recall` / `forget` 接收 `TenantDirectory` 和 `TenantKey`，先 `open_scope`。`fact` 要 `memory.fact`，`episode` 要 `memory.episode`。读取只要求主体为 active。退出不删除切片。

这包不存放成长史或自传。实例上的个人记忆不进这份存储，核心也不提供读写它的接口。核心链路不依赖 `personal_memory`。它默认不安装，由需要的 agent 主动启用。

## 3. 权限

`PermissionStore`、`InMemoryPermissionStore`、`define_role(agent_id, name, capabilities)`、`grant_role`、`grant_capability`、`revoke_*`、`check`、`require` 原样移到 `acn/core/social/permissions/`。异常仍是 `PermissionDenied`、`UnknownRole`、`PermissionNotHeld`、`MembershipError`。角色键仍是 `(agent_id, name)`。

中心化是指：授权和检查只在核心这一份存储上做。agent 实例不再自带一份可以放行的权限账。一次检查的键是 `agent_id × subject`。房东 A 上的角色、授予和能力不能通过房东 B 的 `check`。这与现有跨房东测试的结果相同，执行点改到核心进程。

发现、通信、调用、钱包、`acn org` 的路由仍不调用这套检查。本方案不加那些命令的主体门闩。

`store=` 注入保持不变。目录、记忆、权限要共享同一份 SQLite 时，调用方传入同一个 `SqliteSocialAgentStore`。`default_store()` 每次仍返回一块新的内存存储。

## 4. social_entry 收成 join

内置步骤在服务端，不在 CLI 里再起 Python。`join.ts` 仍只 `POST /agents/join`，成功后写 `~/.acn/config.json`。

`join_agent` 在 `repository.save` 和 `set_alive` 成功之后调用 `register_landlord(agent_id)`。没有主体字段，也不调用 `join`。

脚本里今天的 `core join` 只打印命令名，和这个登记不是同一件事。收进去的是登记房东。主体、定义角色、授予、检查、写记忆留在 `acn.core.social` 的 Python 接口，本方案不新增 `acn subject` CLI。

撤销顺序：

1. 实现移到 `acn/core/social/`。仓库根保留垫片，而且每个子模块都要有垫片：`social_agent/__init__.py`、`multi_tenant`、`memory`、`permissions`、`persistence` 都能 `import`。只留一个包初始化文件接不住现有的 `from social_agent.multi_tenant import ...`。
2. 阶段 C 删除 `skills/acn/scripts/social_entry.py`、垫片和整个 `social_agent/`（含 `README.md`、`IMPLEMENTATION.md`）。`SKILL.md` 去掉 `Bash(python:scripts/social_entry.py)` 和 Social agent entry 那一节，入网一节写明 join 登记房东、不建主体。不在本方案里重排整份 skill。
3. 阶段 C 再放开打包。阶段 A、B 不进镜像。

打包怎么挡住：`Dockerfile` 是 `COPY acn/ ./acn/` 加 `COPY skills/ ./skills/`。阶段 A 起在 `.dockerignore` 和 hatch 的排除里写上 `acn/core/social`。阶段 C 删掉这两条排除，并随脚本删除让镜像里不再有 `social_entry.py`。`packages` 始终是 `["acn"]`。`basedpyright` 的 `include` 在阶段 C 去掉 `social_agent`。

垫片删除之后，`import social_agent` 必须失败。

## 5. 三十六条测试

`tests/social_agent/` 现有 36 个测试函数。迁到 `tests/core/social/`，按新切法改，不把 `skills/acn/scripts/test_orchestrate_chat.py` 的 12 条算进来。先前说的 47 条是当时 35 条 social 测试加上这 12 条编排测试。

凡是调用 `TenantDirectory.join` 的测试，先 `register_landlord`。未登记就 `join` 的用例必须失败。这是新门槛，不是只改导入。

| 文件 | 条数 | 改编 |
|---|---|---|
| `test_tenant_key.py` | 3 | 改导入。键上仍没有 `tenant` 或 `social_agent` 标记 |
| `test_multi_tenant.py` | 8 | 去掉「禁止 import acn」。改为：`Agent` 源码不出现 `TenantKey`；`AgentModel` 列名不变。原有解析、隔离、加入退出保留，加入前先登记。其中一条改为未登记不能 `join` |
| `test_memory.py` | 6 | 社交记忆。加入前先登记。不断言成长史 |
| `test_memory_writes.py` | 3 | 允许写、拒绝写、非 active 不能写。先登记 |
| `test_permissions.py` | 7 | 先登记。检查仍在这套核心存储上 |
| `test_role_catalog.py` | 2 | 同名角色按房东分开。先登记 |
| `test_cross_landlord.py` | 1 | 两个房东、同一个 `user_id`，记忆和权限互不可见。这是跨 agent 拦截的验收 |
| `test_persistence.py` | 1 | 先登记。临时 SQLite 重启后房东标记、成员、`fact`、角色还在。不连 Postgres |
| `test_skill_entry.py` | 5 | 不再要求 `SKILL.md` 含 `social_entry.py`，不再要求打印 `acn join`。解析、加入主体、定义角色、授予、检查、带权限写记忆改为直接调用 `acn.core.social`。一条改为：未登记时 `join` 失败；`join_agent` 在 `social` 已挂上之后，返回的 `agent_id` 已登记且仍无主体，随后才能加入 human 主体。`social is None` 时 join 的响应与现在一致 |

脚本把 `MembershipError` 打到 stderr 的行为随脚本删除，不另留测试。

core 原有测试：不改 `AgentService` 的构造参数；不改 `POST /agents/join` 的响应字段；不加数据库迁移。`tests/routes/test_join_claim_url_shape.py` 桩掉了 `join_agent`，它通过只说明 claim URL 没变。房东登记要靠上面新增的那条服务测试，不能靠这个路由文件。

全量 `pytest` 仍用现有 `addopts`（`--cov=acn`）。验收看失败数是否为零。阶段 A、B 若排除未生效，覆盖率会提前算进镜像里的包；排除生效时，这套模块仍由 `pythonpath = ["."]` 在仓库里被测到。

## 6. 四个阶段

上一阶段验收不过，不开始下一阶段。镜像和 wheel 只在阶段 C 纳入。阶段 D 只改文档，不再改包。

### 阶段 A — 搬进 core，不进镜像

四个子目录移到 `acn/core/social/`。子模块垫片留在仓库根。测试改导入，凡 `join` 处先登记；未登记失败的那条在此落地。`join_agent`、CLI、`SKILL.md` 不动。加上 `acn/core/social` 的 dockerignore 和 hatch 排除。

本阶段遵守三条隐私原则：实例只存储社交记忆的索引和元数据，不存原文。协作时向核心现查，用完即弃，不建加密缓存。进本地缓存前加脱敏过滤层，宁可误杀不可漏网，漏检靠人工审计兜底。搬进核心的是权威副本；不在实例侧新增社交原文缓存。

验收：`tests/core/social` 通过；`import social_agent.multi_tenant` 仍指向同一套类；未登记 `join` 失败，登记后成功且没有主体行；全量 `pytest` 无新增失败；构建出的镜像里没有 `acn/core/social`；`personal_memory/` 仍在仓库根，没有被搬进 `acn/core/social/`；`git diff` 不出现 `acn/core/entities/agent.py`、agent 表模型和 Alembic 版本。

### 阶段 B — join 显式登记

lifespan 挂上目录。`join_agent` 在保存成功之后 `register_landlord`，不调用 `join`。`self.social is None` 时跳过。

本阶段遵守三条隐私原则：实例只存储社交记忆的索引和元数据，不存原文。协作时向核心现查，用完即弃，不建加密缓存。进本地缓存前加脱敏过滤层，宁可误杀不可漏网，漏检靠人工审计兜底。登记房东只写房东标记，不把 fact 或 episode 的原文放到实例。

验收：未登记的 UUID 不能加入主体；`join_agent` 返回的 `agent_id` 已登记，成员表里没有以它为房东的主体；同一个 id 再登记一次仍然没有主体；`social is None` 时响应与现有 join 相同；`test_join_claim_url_shape.py` 通过；`Agent` 与 `AgentModel` 字段不变；镜像里仍然没有 `acn/core/social`。

### 阶段 C — 撤销旧入口，并纳入镜像

删除 `social_entry.py`、垫片、`social_agent/`。不删除 `personal_memory/`。更新 `SKILL.md` 的 allowed-tools 和入网节。去掉阶段 A 的排除。`basedpyright` 的 include 去掉 `social_agent`，保留 `personal_memory`。

本阶段遵守三条隐私原则：实例只存储社交记忆的索引和元数据，不存原文。协作时向核心现查，用完即弃，不建加密缓存。进本地缓存前加脱敏过滤层，宁可误杀不可漏网，漏检靠人工审计兜底。镜像里的核心模块是权威副本，不随包带上社交原文的加密缓存。

验收：`import social_agent` 失败；仓库里没有 `scripts/social_entry.py`；`acn.core.social` 测试仍通过，其中未登记失败、登记后无主体这两条仍在；CLI join 测试仍只断言 `POST /agents/join`；镜像内有 `acn/core/social`，没有 `social_entry.py`；全量 `pytest` 无新增失败。

### 阶段 D — 文档对齐

《多租户设计》第 5 节改为：模块在 `acn/core/social/`，join 登记房东，社交记忆和权限在这一包。个人记忆是可选项，默认不安装，由需要的 agent 主动启用，核心链路不依赖它。`Social Agent 架构设计`里「多租户不进 core」改为同一说法。两份稿同时写入这三条隐私原则：实例只存储社交记忆的索引和元数据，不存原文。协作时向核心现查，用完即弃，不建加密缓存。进本地缓存前加脱敏过滤层，宁可误杀不可漏网，漏检靠人工审计兜底。

验收：两份稿的放置句与本文新切法一致，并含上述三条隐私原则。不改 Dockerfile，不改 wheel。

## 确认前不做的事

不改 `acn/core/entities/agent.py`，不改 `agents` 表，不执行 CLI，不把读取记忆改成按能力门控，不把 SQLite 并进 Postgres，不把 `personal_memory/` 并进核心，不重排整份 `SKILL.md`，不新增主体 CLI，不在阶段 A 或 B 把 `acn/core/social` 打进镜像。核心合并仍待确认。
