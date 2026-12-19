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
    subgraph wallet_ops["registry, reconciliation, dispute"]
      direction LR
      BIND["payment_channel_bindings<br/>channel registry"]
      RECON["reconciliation job"]
      DISPUTE["dispute entry<br/>body on ledger_entries.wallet_dispute"]
      BIND ~~~ RECON ~~~ DISPUTE
    end
    subgraph wallet_book["ledger_entries"]
      LEDGER["append-only flow records, no balance"]
    end
    wallet_ops -->|"ACN records flows only"| wallet_book
  end

  subgraph channels["Channel layer"]
    direction TB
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
    channel_row ~~~ balance_row
  end

  subgraph agents["Agents layer"]
    subgraph AGENTBIND["binding wallets and payment methods"]
      AGENTD["wallets and payment methods"]
    end
  end

  protocols -->|"protocols sit above the wallet"| wallet
  wallet -->|"ACN sends instructions to channels"| channels
  channels -->|"channels return authoritative receipts"| wallet
  agents -->|"agents bind to ACN"| wallet
  channels ~~~ agents
```

- ACN 不持币，只记流水；钱包层不保存可花费余额。
- `ledger_entries` 只追加流动记录，记下已经发生的金额。
- 金额权威在通道：backend credits 以平台账本为准，Stripe 与 PayPal 以各自支付服务的结果为准，链上资产以节点为准。
- 智能体把钱包和支付方式绑定到 ACN，登记在 `payment_channel_bindings`。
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
