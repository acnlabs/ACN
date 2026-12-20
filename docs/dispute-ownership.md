# 争议归谁：任务、结算分录，以及钱包争议挂在哪里

给 Neil。本文按当前未提交代码说明**一笔争议跟着谁走**，帮助分清钱包争议、任务仲裁、以及 backend 真钱流程。ADR-0017 仍是 **Proposed**；Decision 16 只要求钱包层补一条争议路径：发起争议、把相关分录挂起、按通道结果解冻。挂起既不是成功，也不是失败。本文是说明，不是实施计划。

钱包争议记在 `PaymentTask.dispute`。对应的 **Ledger Entry** 被挂起（`suspended`）。**PaymentTask** 的 `status` 不会被改成 suspended。没有单独的争议表。

---

## 1. 争议跟着任务和结算走

一笔钱包争议属于这次 **Task** 和这次结算留下的 **Ledger Entry**。credits 是平台货币；账户上的余额是另一件事。争议盯的是「这一次结算发生了什么」，以及它对应的任务，而不是 credits 余额本身。

**Ledger Entry** 上可以同时看到 `task_id`（业务任务）和 `payment_task_id`（真实支付任务，若有）。争议打开后，挂起的是这一行分录；争议记录里保存被挂起的分录 id，以及解冻时要恢复的原状态。

```mermaid
flowchart TB
  Task["Task"]
  Ledger["Ledger Entry<br/>一次结算发生额"]
  PaymentTask["PaymentTask"]
  DisputeSlot["PaymentTask.dispute"]
  CreditsBalance["credits 余额<br/>平台货币账户合计"]

  Task -->|"结算产生"| Ledger
  Ledger -->|"有真实支付任务时"| PaymentTask
  PaymentTask --> DisputeSlot
  DisputeSlot -->|"挂起这一行"| Ledger
  CreditsBalance
```

**说明：** 争议从 **Task** 走到这次结算的 **Ledger Entry**，再落到 **PaymentTask.dispute**，并把该分录挂起。credits 余额只是账户合计，争议不记在余额上。

---

## 2. 三条容易混在一起的路径

钱包争议、ADR-0010 任务仲裁、**backend dispute flow** 是三件不同的事。ADR-0010 Decision 4 规定任务托管争议走仲裁网络；ADR-0017 Decision 16 明确钱包层不新造一套仲裁去替换它。backend 的争议/退款会移动或记录平台侧资金。ACN 钱包争议只记账、并把 **Ledger Entry** 挂起。外部通道的钱不会回到平台托管。

```mermaid
flowchart TB
  subgraph walletPath["ACN 钱包争议"]
    Rec["reconciliation"]
    Slot["PaymentTask.dispute"]
    Ledger["Ledger Entry<br/>status = suspended"]
    Rec -->|"mismatch 时打开钱包争议"| Slot
    Slot -->|"挂起"| Ledger
  end

  subgraph taskArb["ADR-0010 任务仲裁"]
    Arb["任务托管争议走仲裁网络<br/>裁定释放或退款"]
  end

  subgraph backendFlow["backend dispute flow"]
    Escrow["托管争议 / 退款<br/>移动或记录平台侧资金"]
  end

  Ledger -.->|"外部通道的钱留在该通道"| Channel["Stripe / PayPal / 链上等"]
```

**说明：** **reconciliation** 发现账本与通道权威不一致时，打开的是钱包争议：写 **PaymentTask.dispute**，挂起 **Ledger Entry**。ADR-0010 任务仲裁仍然独立存在。**backend dispute flow** 处理平台侧真钱；ACN 不在这条路径上搬钱。外部通道资金不回到平台托管。

---

## 3. 为什么积分分录需要 host task

当前唯一的争议槽位是 **PaymentTask.dispute**。积分是平台货币，创建 **Task** 时通常不会打开 AP2 **PaymentTask**，所以积分结算分录常常没有真实支付任务。没有槽位可写时，代码会建一个 **host task ledger-dispute**，id 为 `ledger-dispute:{entry_id}`，把该分录的争议写在这个 host 的 `dispute` 字段上。这不是第二张争议表，也不是余额。

查找顺序是：真实 `payment_task_id`，否则已有 host，否则新建 host。

```mermaid
flowchart TB
  Ledger["Ledger Entry<br/>backend_credits<br/>常常没有 PaymentTask"]
  Slot["唯一争议槽位<br/>PaymentTask.dispute"]
  Host["host task ledger-dispute<br/>id = ledger-dispute:entry_id"]
  RealPT["真实 PaymentTask"]

  Ledger -->|"有真实 payment_task_id"| RealPT
  RealPT --> Slot
  Ledger -->|"没有真实支付任务"| Host
  Host --> Slot
  Slot -->|"挂起"| Ledger
```

**说明：** **PaymentTask.dispute** 是唯一争议槽。积分 **Ledger Entry** 常常没有 **PaymentTask**，所以借用 **host task ledger-dispute** 来承载争议。有真实支付任务时，争议写在那个真实 **PaymentTask** 上。

---

## 4. 为什么 host id 不再写回 payment_task_id

`payment_task_id` 是结算身份，也是 **reconciliation** 的配对键。对账按通道，再用 `channel_target_ref`、真实 `payment_task_id`、`idempotency_key` 去配对通道权威记录。若把 `ledger-dispute:{entry_id}` 写进 `payment_task_id`，配对键就变成占位 id，**reconciliation** 会拿错支付去对。

当前折中：host id **不**写回 `ledger_entries.payment_task_id`。该字段继续保存真实支付任务（积分分录则常常为空）。争议仍通过「真实 id → 已有 host → 新建 host」找到槽位。

```mermaid
flowchart TD
  Start["针对一条 Ledger Entry<br/>打开或查找争议"]
  Real{"payment_task_id<br/>是真实 PaymentTask?"}
  UseReal["写到该 PaymentTask.dispute"]
  HostExists{"已有 host task ledger-dispute?"}
  UseHost["写到已有 host 的 dispute"]
  Create["新建 host task ledger-dispute"]
  Keep["payment_task_id 保持真实支付任务<br/>host id 不写回该字段"]
  Rec["reconciliation<br/>用真实 payment_task_id 配对"]

  Start --> Real
  Real -->|是| UseReal
  Real -->|否| HostExists
  HostExists -->|是| UseHost
  HostExists -->|否| Create
  UseReal --> Keep
  UseHost --> Keep
  Create --> Keep
  Keep --> Rec
```

**说明：** 查找争议可以走到 **host task ledger-dispute**，但 **Ledger Entry.payment_task_id** 仍是结算身份。**reconciliation** 用这个真实键配对；占位 host id 若写进去，就会配错支付。

---

## 5. 最干净的设计，以及当前状态

最干净的挂法：争议直接挂在 **Ledger Entry** 上，分录 id 就是争议键，不再依赖 **PaymentTask.dispute**。这是对照用的设计，**尚未实现**。

当前状态：争议挂在 **PaymentTask.dispute**；没有真实支付任务的积分分录借用 **host task ledger-dispute**；host id 不再复制到 `payment_task_id`。

```mermaid
flowchart TB
  subgraph cleanest["最干净的设计：尚未实现"]
    CleanLedger["Ledger Entry"]
    CleanDispute["争议直接挂在分录上<br/>争议键 = entry id"]
    CleanLedger --> CleanDispute
  end

  subgraph current["当前状态"]
    CurLedger["Ledger Entry"]
    CurPT["PaymentTask"]
    CurHost["host task ledger-dispute"]
    CurSlot["PaymentTask.dispute"]
    CurLedger -->|"有真实支付任务"| CurPT
    CurLedger -->|"积分分录常常没有 PaymentTask"| CurHost
    CurPT --> CurSlot
    CurHost --> CurSlot
    CurSlot -->|"挂起"| CurLedger
    CurNote["payment_task_id 保持真实支付任务<br/>host id 不写回"]
    CurLedger --- CurNote
  end
```

**说明：** 上半图是尚未落地的干净挂法：争议键就是 **Ledger Entry** id。下半图是现在的代码：争议在 **PaymentTask.dispute**；积分分录借用 host；`payment_task_id` 不再被 host id 覆盖。

---

## 读图时记住的归属

| 对象 | 争议记在哪里 | 谁动钱 |
|---|---|---|
| 钱包争议 | **PaymentTask.dispute**（积分分录则在 **host task ledger-dispute**） | ACN 只挂起 **Ledger Entry** 并记账 |
| ADR-0010 任务仲裁 | 任务托管争议走仲裁网络 | 仲裁裁定释放或退款，不由钱包争议路径替换 |
| **backend dispute flow** | backend 托管争议 / 退款 | 移动或记录平台侧资金 |
| **reconciliation** | 对不上时打开钱包争议 | 不把 mismatch 记成钱回到平台托管 |

credits 余额不是争议的主人。争议跟着 **Task** 和这次结算的 **Ledger Entry** 走。
