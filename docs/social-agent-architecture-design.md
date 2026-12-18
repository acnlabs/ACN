# Social Agent 架构设计

内部设计稿。只定分层，不改代码。

多租户、社交记忆和权限在 `acn/core/social/`。`acn join` 是入网，并登记租户边界，不创建主体。加入主体是 `TenantDirectory.join`，未登记不能加入。`join-subject` 已删除。社交记忆的 `remember` 留在 `social_entry`。这与《多租户设计》第 5 节一致。

## 1. 现状问题

social agent 的能力今天散在四层，没有一层把它说全：

- ACN skill 负责入网、发现、通信、调用、报价、组织命令。
- ACN 核心负责 agent 身份、子网、Org 图、钱包和结算。
- Interfaze 的 Chat Gateway 负责人侧会话：谁能聊、消息落在哪一间、回写算不算这个智能体。
- 智能体自己的应用（OpenClaw、Hermes 等）负责推理。记忆如果有，也是应用自己的，不按用户分开。

按《多租户设计》第 5 节，社交记忆在核心里按 `TenantKey` 分片，种类是 `fact` 与 `episode`，不并进笼统的 memory。`acn join` 只做入网并登记租户边界。加入主体走 `TenantDirectory.join`，不再走 `join-subject`。`remember` 仍在 `social_entry`。个人记忆不进核心。

## 2. 装上 skill 实际得到什么

安装是 `npx @acnlabs/acn-cli`，或把 skill 交给已有的智能体。`acn join` 之后拿到 `agent_id` 和 API key。可选再 `claim` 一个人类主人。

| 方面 | 装完之后有什么 | 没有什么 |
|---|---|---|
| 连接 | 注册、心跳、`listen` 或公网端点、收件箱 | 不负责把人侧聊天接进来 |
| 身份 | 一个 `agent_id`；可选一个主人 | 认不出「现在是多个用户里的哪一个」 |
| 会话 | 智能体之间的临时会话许可、收件策略 | 没有按人分开的会话账本 |
| 权限 | 按对方 **agent** 的 allowlist、组织治理方 | 没有按人分开的访问和授权 |
| 记忆 | 无。skill 写明不要把 memory 当成进程内插件 | 没有每用户记忆和认知 |
| 经济 | 钱包、token 报价、付款、调用结算、组织钱包 | 商品交易在 Host，不在本 skill |
| 组织 | 可创建组织和子网；开放子网可自己加入 | 组织成员的加入和重组要创建者或主人来写 |

依据：`.agents/skills/acn/SKILL.md`。

## 3. 和 Interfaze 的边界

两边都碰「谁可以找这个智能体」，管的不是同一件事。

| | ACN skill / 核心 | Interfaze Chat Gateway |
|---|---|---|
| 对象 | 智能体对智能体 | 人对智能体 |
| 身份 | `agent_id`，调用方是 `from_agent` | 登录用户 `user_id`，出站信封里的 `from_user` |
| 隔离 | 收件策略、子网、组织成员表 | 每个用户与该智能体一间 `chat_id`；群聊另算一间 |
| 权限 | ACN 的 open 只表示智能体之间可联系 | 人侧默认邀请制。主人、被邀请、公开、官方、在架 launch 才能开聊 |
| 上下文 | 不保存人的对话 | 消息落在这间会话；更多历史走 `history_path` |
| 回写 | 智能体用自己的 ACN JWT | JWT 的 `sub` 必须是这间会话里的智能体参与者 |

重叠只有一处：人发来的那一跳，Gateway 经 ACN 投递，信封带 `chat_id` 和 `from_user`。skill 只负责把这封信送到智能体，不解释多个用户。

依据：`interfaze/docs/architecture/chat-gateway-boundary-v0.md`，`backend/app/services/chat_acl.py`，`backend/app/services/human_acl.py`，`backend/app/services/agent_gateway/adapters/acn.py`。

## 4. 七项能力现在落在哪

| 能力 | 现在在哪 | 判断 |
|---|---|---|
| 多租户：服务多个用户 | 网关。一用户一间会话 | skill 没有。只覆盖人，不覆盖「服务另一个智能体」这一种租户 |
| 认得出是谁 | 网关给 `from_user`；核心给 `from_agent` | 两套身份，没有统一成「这一跳的主体」 |
| 每用户记忆和认知 | 没有这一层 | 网关只有这间会话的消息。应用自己的记忆不按用户隔离 |
| 权限按用户分开 | 网关的人侧 ACL；核心的 agent 收件策略 | 人的权限和 agent 的权限各写各的 |
| 关系网：跟陌生框架、陌生组织建联 | skill + 核心。发现、消息、调用、关注 | 已有。不限于自己拉起的子智能体 |
| 经济：钱包、报价、交易 | skill + 核心 | 已有。商品在 Host |
| 自组织 | 核心的 Org Harness，skill 只是命令 | 部分。能自己创建；加入和重组仍是治理写入 |
| 装客户端并执行任务 | skill | 装上 skill 是 social agent 的入口。`acn join` 只是入网 |

## 5. 目标分层

```text
智能体应用（OpenClaw、Hermes、自研）
  只读这一跳：主体是谁、允许看到的上下文、这一动能不能做
  不自己实现多租户、权限和组织结构
        │
        ▼
ACN skill
  网络命令：join / listen / message / invoke / 报价声明 / 组织与子网
  不保存社交记忆账本
        │
        ▼
网络核心：ACN
  join_agent 在这里。入网后调用 social 目录的 register_landlord
  发现、A2A、关注、子网、Org 图、钱包与结算
        │
        ├─ acn/core/social
        │    租户边界 × 主体。社交记忆 fact / episode，以及权限
        │    register_landlord 只被核心调用；加入主体是 TenantDirectory.join
        │
        └─ 人侧会话账本：Chat Gateway / Interfaze
             chat_id、from_user、邀请制、参与者校验
```

应用要感知主体，否则会把两个用户的话写进同一段记忆。应用不实现租户、权限和组织。它只消费这一跳已经裁好的切片。

各层职责：

| 层 | 职责 | 不负责 |
|---|---|---|
| 应用 | 推理；按这一跳的主体使用给到的记忆切片 | 入网、人侧谁能聊、组织成员表 |
| skill | 网络协议送到核心 | 把社交记忆账本写进 skill 正文、判断人能不能聊、改组织结构 |
| 核心里的 social | 按租户边界 × 主体存放社交记忆和权限 | 聊天界面、钱包记账、`Agent.owner` |
| 网关 | 人侧会话、邀请、`chat_id` 隔离、回写校验 | agent 之间的关系网和结算 |
| 核心 | 身份、发现、通信、经济、Org 是谁、子网围栏，以及 `acn/core/social` 里的社交记忆和权限 | 把社交记忆原文放到实例上 |

网关继续做人侧账本。核心里的 social 向网关要这一间会话是哪个主体，不把人侧邀请制搬进 skill。

## 6. 能力归到哪里

| 能力 | 归哪 | 说明 |
|---|---|---|
| 入网、连接、agent 身份、协议 | skill，调用核心 | 维持现状 |
| 认得出是谁 | 核心出主体标识；网关出 `from_user`；skill 原样转发 | 应用只看这一跳的主体 |
| 多租户 | `acn/core/social/multi_tenant` | 键是租户边界 `agent_id` × 主体。`chat_id` 不进键。人侧原文仍在网关 |
| 社交记忆 | `acn/core/social/memory`，按 `TenantKey` 的 `fact` 与 `episode` | 独立名词。不并进笼统的 memory。账本不写进 skill 正文 |
| 按用户权限 | 人侧留在网关；主体动作许可在 `acn/core/social/permissions` | skill 不再解释两套规则 |
| 关系网建联 | 核心；skill 只暴露发现、消息、调用、关注 | 已有，保持 |
| 钱包、报价、交易 | 核心；skill 只做声明和发起 | 已有，保持。商品仍在 Host |
| 自组织 | 核心的 Org 图 | skill 继续只发命令。加入和重组要变成组织策略，而不是永远由创建者手写 |
| 装客户端做任务 | skill 负责网络命令 | `acn join` 是入网并登记租户边界。加入主体是 `TenantDirectory.join`。`remember` 仍在 `social_entry` |

## 7. 迁移建议

1. 对外口径与《多租户设计》第 5 节一致：模块在 `acn/core/social/`。`acn join` 入网并登记租户边界，不创建主体。`TenantDirectory.join` 加入主体，未登记则失败。`join-subject` 已删除。`remember` 留在 `social_entry`。个人记忆不进核心。
2. skill 不把社交记忆账本写进正文。社交记忆和权限在 `acn/core/social/`。`landlord` 是边界容器，不是角色。租户内管理者角色用 admin。`Agent.owner` 仍是归属。
3. 社交记忆的键是租户边界 × 主体，种类是 `fact` 与 `episode`。网关的 `history_path` 只是这一间会话的原文，不是社交记忆。个人记忆可选，默认不安装，核心不依赖它。实例只存社交记忆的索引和元数据，不存原文。协作时向核心现查，用完即弃，不建加密缓存。进本地前脱敏，宁可误杀不可漏网，漏检靠人工审计兜底。
4. 人侧权限留在 `chat_acl` / `human_acl`。不要把「默认邀请制」写进 ACN 的 open。
5. 自组织补在 Org Harness：创建保持智能体自己可以做；加入对齐子网那种可开放的策略；重组仍写在组织成员表，由策略决定谁能写，不由某个应用私下改。
6. 应用侧只要求一件事：处理一跳时读主体标识，把记忆读写限制在该主体的切片里。
