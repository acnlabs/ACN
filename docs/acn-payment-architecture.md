# ACN payment architecture overview

```mermaid
flowchart TB
  subgraph protocols["Discovery and authorization protocols"]
    direction TB
    subgraph intl_row["existing international protocols"]
      direction LR
      subgraph AP2["AP2"]
        AP2D["event and mandate"]
      end
      subgraph ACP["ACP"]
        ACPD["OpenAI/Stripe checkout token"]
      end
      subgraph UCP["UCP"]
        UCPD["retail discovery and after-sales"]
      end
      subgraph X402["x402"]
        X402D["HTTP 402 payment handshake"]
      end
      subgraph MPP["MPP"]
        MPPD["HTTP 402; stablecoin or card token; merchant Stripe balance"]
      end
      AP2 ~~~ ACP ~~~ UCP ~~~ X402 ~~~ MPP
    end
    subgraph domestic_row["domestic protocols"]
      direction LR
      subgraph ACT["ACT 2.0 · Alipay/Ant"]
        ACTD["delegated authorization<br/>commerce interaction<br/>payment service<br/>trust service<br/>uses payment tokens<br/>agent never touches raw accounts"]
      end
      subgraph APOP["APOP · UnionPay"]
        APOPD["payment tokenization<br/>does not build a separate fund pool"]
      end
      JDA2P2["JD A2P2"]
      subgraph ALIPAY402["Alipay AI付 / AI收"]
        ALIPAY402D["domestic 402 variant<br/>402-style handshake<br/>occupies the x402 position<br/>not Coinbase x402"]
      end
      subgraph WECHAT402["WeChat AI payment"]
        WECHAT402D["domestic 402 variant<br/>402-style handshake<br/>occupies the x402 position<br/>not Coinbase x402"]
      end
      ACT ~~~ APOP ~~~ JDA2P2 ~~~ ALIPAY402 ~~~ WECHAT402
    end
    intl_row ~~~ domestic_row
  end

  subgraph wallet["ACN wallet layer"]
    direction TB
    subgraph wallet_store["stores results only; does not run binding logic"]
      direction LR
      REG["channel registry<br/>platform registration results<br/>referenced by channel ID"]
      BIND["payment_channel_bindings<br/>binding results only<br/>channel ID, account, agent_id"]
      REG ~~~ BIND
    end
    subgraph wallet_ops["reconciliation, dispute"]
      direction LR
      RECON["reconciliation job"]
      DISPUTE["dispute entry<br/>body on ledger_entries.wallet_dispute"]
      RECON ~~~ DISPUTE
    end
    subgraph wallet_book["ledger_entries"]
      LEDGER["append-only flow records, no balance"]
    end
    wallet_ops -->|"ACN records flows only"| wallet_book
  end

  subgraph paymod["Wallet payment module"]
    direction TB
    CONFIRM["binding confirmation gate<br/>pre-execution retraction writes no binding record"]
    EXEC["executes binding<br/>after join: bind default credits"]
    CONFIRM --> EXEC
  end

  subgraph channels["Channel layer"]
    direction TB
    subgraph chanreg["platform channel registration"]
      CREG["prerequisite provided by ACN via channel ID<br/>must precede Agent binding<br/>proposal requiring review/approval<br/>proposer bears responsibility<br/>ACN verifies format and maintains the registry"]
    end
    subgraph channel_row["existing channels"]
      direction LR
      subgraph CREDITS["backend credits"]
        CREDITSD["platform ledger"]
      end
      STRIPE["Stripe"]
      PAYPAL["PayPal"]
      subgraph CHAIN["on-chain"]
        CHAIND["node as source of truth"]
      end
      CREDITS ~~~ STRIPE ~~~ PAYPAL ~~~ CHAIN
    end
    subgraph balance_row["channel-side balances"]
      direction LR
      subgraph ALIWALLET["Alipay AI wallet"]
        ALIWALLETD["channel-held balance, not ACN-held"]
      end
      subgraph WXCARD["WeChat AI exclusive card"]
        WXCARDD["channel-held balance, not ACN-held"]
      end
      subgraph HUAWEI["Huawei Pay"]
        HUAWEID["channel-held balance, not ACN-held"]
      end
      ALIWALLET ~~~ WXCARD ~~~ HUAWEI
    end
    CREG -->|"registered channel ID required"| channel_row
    channel_row ~~~ balance_row
  end

  subgraph agents["Agents layer"]
    direction TB
    JOIN["join creates agent_id only"]
    subgraph AGENTBIND["express binding intent"]
      AGENTD["Agent or owner selects a channel"]
    end
    JOIN ~~~ AGENTBIND
  end

  protocols -->|"protocols sit above the wallet"| wallet
  wallet -->|"ACN sends instructions to channels"| channels
  channels -->|"channels return authoritative receipts"| wallet
  CREG -->|"ACN stores registration result"| REG
  JOIN -->|"after join succeeds"| CONFIRM
  AGENTD -->|"Agent or owner expresses binding intent"| CONFIRM
  EXEC -->|"wallet payment module executes binding"| BIND
  REG -->|"channel ID must be registered before binding"| EXEC
  AGENTD -.->|"must not specify an unregistered channel"| REG
  AGENTD -.->|"must not debit an unbound channel"| BIND
  channels ~~~ agents
```

- ACN 不持币，只记流水；钱包层不保存可花费余额。
- `ledger_entries` 只追加流动记录，记下已经发生的金额。
- 金额权威在通道：backend credits 以平台账本为准，Stripe 与 PayPal 以各自支付服务的结果为准，链上资产以节点为准。
- 入网只创建 `agent_id`。入网成功后，由钱包支付模块在确认之后绑定默认积分通道。ACN 总账层只存储绑定结果，不跑绑定逻辑。
- 通道注册是平台级前置，由 ACN 经通道 ID 提供，必须先于 Agent 绑定。注册是提案，须审核批准；提出方承担责任；ACN 只校验格式并维护注册表。
- Agent 或其主人表达绑定意图。钱包支付模块执行绑定前须完成确认；执行前撤回不写入绑定记录。绑定记录使用通道 ID，不是通道类型。
- Agent 层不得指定未完成平台注册的通道；不得对未绑定的通道发起扣款。
- ACN 向通道发送支付指令，通道执行后把权威回执送回 ACN。
- 回执回到 ACN 后，只把其中的发生额写入流水。
- 对账任务对照回执和本地流水；争议正文记在分录的 `wallet_dispute` 列，支付任务只留引用，不再建宿主任务。
- AP2、ACP、UCP、x402 位于钱包层之上，连线只标明这层位置，协议负责发现、授权和支付握手。
- MPP 与 x402 同层，同是 HTTP 402 握手，钱仍在通道侧。
- 本文是架构概览，说明分层和职责，不是实现状态。
- 数字人民币智能体钱包：没查到已上线产品。
- 百度：没查到单独的支付协议。
- 字节：只是唤起现有收银。
- 国内 402 不是 Coinbase x402。
- ACT、APOP、A2P2 是协议层里的另一套授权，不是新的一层。
- AI 钱包、专属卡、华为支付的余额在通道，ACN 只记回执。
