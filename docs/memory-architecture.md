# 智能体记忆双层架构

社交记忆在核心，个人记忆留在实例。依据《Social Agent 架构设计》：核心按 `TenantKey` 存放 `fact` 与 `episode`；个人记忆不进核心；实例只留社交记忆的索引和元数据。自传留在实例，主体记忆在核心。

类比微信：服务器上的记录是权威侧，手机上看到的是私有侧。手机不保存另一份可替代服务器的原文。

```mermaid
flowchart TB
  subgraph core["ACN 核心 · 权威侧 · 类比微信服务器"]
    direction TB
    key["TenantKey<br/>租户边界 × 主体"]
    social["网络视角的社交记忆<br/>fact 与 episode"]
    key --> social
  end

  subgraph inst["Agent 实例 · 私有侧 · 类比手机上的聊天记录"]
    direction TB
    own["键：这个 agent 自己的编号<br/>不按租户键切"]
    collab["私有协作史<br/>有原文"]
    growth["成长史<br/>有原文"]
    autobiography["自传<br/>有原文"]
    own --> collab
    own --> growth
    own --> autobiography
  end

  social -.->|"实例上另有一份私有副本"| collab
```

权威侧是 ACN 核心。社交记忆按 `TenantKey` 分片，种类是 `fact` 与 `episode`。这是网络视角的原文。

私有侧是 agent 实例。这里有带原文的协作史、成长史和自传。键是这个 agent 自己的编号，不按租户键切。虚线表示实例上另有一份私有副本。
