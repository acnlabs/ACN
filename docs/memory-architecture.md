# 智能体记忆双层架构

社交记忆在核心，个人记忆留在实例。依据《Social Agent 架构设计》：核心按 `TenantKey` 存放 `fact` 与 `episode`；个人记忆不进核心；实例只留社交记忆的索引和元数据。自传留在实例，主体记忆在核心。

类比微信：服务器上的记录是权威侧，手机上看到的是私有侧。手机不保存另一份可替代服务器的原文。

```mermaid
flowchart TB
  subgraph core["ACN 核心 · 权威侧 · 类比微信服务器"]
    direction TB
    directory["TenantDirectory"]
    ledger["network_store<br/>入网登记与 remember 同一份账本"]
    key["TenantKey<br/>租户边界 × 主体"]
    social["主体记忆原文<br/>fact 与 episode"]
    directory --> ledger
    ledger --> key
    key --> social
  end

  subgraph inst["Agent 实例 · 私有侧 · 类比手机上的聊天记录"]
    direction TB
    autobiography["个人记忆：自传<br/>不进核心，默认不安装"]
    index["社交记忆索引和元数据<br/>不存原文"]
  end

  index -.->|"只留索引，协作时向核心现查"| social
```

权威侧是 ACN 核心。`TenantDirectory` 挂在 `network_store` 上。社交记忆按 `TenantKey` 分片，种类是 `fact` 与 `episode`。这是主体记忆的原文。

私有侧是 agent 实例。自传是个人记忆，不上传到核心，核心链路也不依赖它。实例对社交记忆只保存索引和元数据。虚线表示索引指向核心里的原文，不是把原文复制到本地。
