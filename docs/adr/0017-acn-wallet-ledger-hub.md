# ADR-0017: ACN 钱包总账中枢与多通道绑定 (ACN Wallet Ledger Hub and Multi-Channel Binding)

**Status:** Formal
**Date:** 2026-12-18
**Revised:** 2026-12-19。Neil 批准争议改挂 Ledger Entry，迁移一次切换，本 ADR 从 Proposed 推进到 Formal。
**Deciders:** Neil
**Supersedes:** 本 ADR 已是 Formal。对 ADR-0009 的 Decision 1、3、4、5，以及 ADR-0010 的 Decision 5 的逐条替换仍未写入那两份原文。替换时只改这些被点名 Decision 的状态，不整份撤掉。仍然有效：ADR-0009 的 Decision 2（可靠性来自对账，不来自 push；丢通知只影响延迟，不影响正确性）；ADR-0010 除 Decision 5 以外的托管条款——Decision 1 托管窗口（按单，仅急性 paid→fulfilled-and-accepted）、Decision 2 普遍托管（全体卖家，无即时结算档）、Decision 3 释放条件（托管释放 / 退款触发）、Decision 4 仲裁（争议走仲裁网络）。本次只改本文件，不改那两份原文，审计链保留。将来写入那两份文件时，也只改被点名的那些 Decision 的状态。
**Related:** [ADR-0009](0009-agentplanet-commerce-layered-architecture.md)、[ADR-0010](0010-marketplace-buyer-protection-escrow.md)（原文未改，审计链保留；它们仍保持各自文件里写下的状态。逐条替换 ADR-0009 Decision 1、3、4、5 与 ADR-0010 Decision 5 仍未写入那两份原文，不整份撤掉；ADR-0009 Decision 2 与 ADR-0010 Decision 1–4 仍然有效）

编号取 0017：`0011-seller-staking-deposit-graduated-reputation.md`（ADR-0011: Seller Staking, Deposit & Graduated Reputation）已经占用 0011，0012–0016 也已有文件。本文件不覆盖其中任何一份。

---

## Context

ADR-0009 与 ADR-0010 目前仍是已接受的原文，本文件不改它们。

ADR-0009 的金额模型是：Decision 1 把 backend store + wallet 定为唯一账本，订单状态和结算（含 credits、退款、Alipay/PayPal 充值 top-ups）只住在 backend 账本，结算不复制进 ACN；充值（top-ups）只属于 Decision 1 的说法。Decision 3 把 ACN/AP2 定为协议与事件层，不当账本。Decision 4 是买方支付轨道：轨道在账本之下，Alipay AI Pay 让 agent 买方自主付给商店，扣款成功之后才在 backend 账本结算。Decision 5 明确单一账本，禁止在 ACN 再记一套金额真相；AP2 `PaymentTask` 仍可镜像事件，backend wallet 是唯一结算记录。ADR-0010 的 Decision 5 沿用同一约束：托管是 backend 钱包子账户，不在 ACN/AP2 镜像为金额真相。

Neil 的定案要求 ACN 持有一本总账，按绑定通道登记发生额；这与「金额真相只在 backend」相对。本 ADR 自己的通道分工：ACN 钱包的绑定通道（backend 积分、链上、Stripe、PayPal 等）是平级的，不按人类或 Agent 分流。每个通道的用途由绑定方决定。backend 积分通道的充值换积分逻辑属于 backend 或第三方平台，不在 ACN 内。Agent 可以直接用 ACN 上绑定的 Stripe、PayPal、链上通道进行业务支付，钱不经平台。ACN 总账对所有通道一视同仁，只记发生额。ACN 只记账、发指令，不持币、不碰款。

本文件记录这组定案，状态为 Formal。ADR-0009 与 ADR-0010 的原文、状态和 Decision 编号仍在原处。不要把那两份文件读成已经被本 ADR 改过。逐条替换 ADR-0009 的 Decision 1、3、4、5 以及 ADR-0010 的 Decision 5，仍要另做；那一步不在本次范围内。替换时只改这些被点名 Decision 的状态，不整份撤掉。仍然有效：ADR-0009 的 Decision 2（可靠性来自对账，不来自 push；丢通知只影响延迟，不影响正确性）；ADR-0010 的 Decision 1 托管窗口、Decision 2 普遍托管、Decision 3 释放条件、Decision 4 仲裁。两份原文本次仍不修改，审计链保留。

---

## Decision

以下条目是要执行的决定，不是对当前代码的描述。

1. **ACN 持有一本总账。** 每个绑定通道登记一行，通道包括 backend 积分、链上、Stripe、PayPal 等。流水分条，按通道记发生额。

2. **ACN 不持币、不碰款。** ACN 只记账和发指令。实际资金动作由各通道实现执行。

3. **backend 积分钱包是默认绑定通道。** 充值换积分逻辑属于 backend 或第三方平台，不在 ACN 内。Agent 入网时由 ACN 自动开通并绑定。ACN 通过该通道的调用结果回写发生额。ACN 不直接改 backend 的账。

4. **ACN 钱包的绑定通道（backend 积分、链上、Stripe、PayPal 等）是平级的，不按人类或 Agent 分流。** 每个通道的用途由绑定方决定。backend 积分通道的充值换积分逻辑属于 backend 或第三方平台，不在 ACN 内。Agent 可以直接用 ACN 上绑定的 Stripe、PayPal、链上通道进行业务支付，钱不经平台。ACN 总账对所有通道一视同仁，只记发生额。

5. **回写一致性：通道未成功，总账不能先标成功。** backend 或任一通道调用失败时，ACN 总账不能先标成功。先拿到通道的成功结果，再记入总账；失败记失败，不记成功。

6. **本 ADR 与 ADR-0009 Decision 1、3、4、5 以及 ADR-0010 Decision 5 的关系。** 接受后只逐条替换这些 Decision，不整份撤掉两份 ADR。ADR-0009 Decision 1 把金额真相 exclusive 放在 backend，充值（top-ups，含 credits、退款、Alipay/PayPal 充值）只属于这一条，结算不复制进 ACN。Decision 3 把 ACN/AP2 定为协议与事件层，不当账本。Decision 4 是买方支付轨道：轨道在账本之下，Alipay AI Pay 让 agent 买方自主付给商店，扣款成功之后才在 backend 账本结算。Decision 5 与 ADR-0010 Decision 5 禁止在 ACN 再记一套金额真相；旧文禁止的是第二套金额真相，AP2 `PaymentTask` 仍可镜像事件。ADR-0010 Decision 5 的托管仍是 backend 钱包子账户，不在 ACN/AP2 镜像为金额真相。本 ADR 改为：总账在 ACN。ACN 钱包的绑定通道（backend 积分、链上、Stripe、PayPal 等）是平级的，不按人类或 Agent 分流。每个通道的用途由绑定方决定。backend 积分通道的充值换积分逻辑属于 backend 或第三方平台，不在 ACN 内。Agent 可以直接用 ACN 上绑定的 Stripe、PayPal、链上通道进行业务支付，钱不经平台。ACN 总账对所有通道一视同仁，只记发生额。这是接受后对被点名 Decision 的替换，不是对那两份原文的就地修改。仍然有效：ADR-0009 Decision 2（可靠性来自对账，不来自 push；丢通知只影响延迟，不影响正确性）；ADR-0010 Decision 1 托管窗口（按单，仅急性 paid→fulfilled-and-accepted）、Decision 2 普遍托管（全体卖家，无即时结算档）、Decision 3 释放条件（托管释放 / 退款触发）、Decision 4 仲裁（争议走仲裁网络）。ADR-0009 与 ADR-0010 在本文件写入时仍是原条文，审计链保留。本 ADR 一旦接受，只改这些被点名 Decision 的状态，不整份撤掉。

技术落点同样是决定，不附代码。

7. **生产环境（设置了 `DATABASE_URL`）用 PostgreSQL 新表记总账。** 例如 `ledger_entries`：通道、方向、发生额、幂等键、关联的任务或支付标识。新建 SQLAlchemy repository；若要和任务结算写在同一事务里，再接入现有 Unit of Work。

8. **Redis 只做带过期时间的副本，不是账本权威。** 没有 PostgreSQL 的部署不能把总账权威放在 Redis。

9. **写入发生在通道结果返回之后的服务层。** 不在 `wallet_client` 或 escrow HTTP 客户端里顺手写账。

10. **本 ADR 是定案，不是对现状的描述。** 当前 ACN 没有总账表；`wallet_client` 只是 HTTP；AP2 `PaymentTask` 在 Redis 里是事件镜像；平台积分余额仍在 backend。读这些句子是为了划清「今天的代码」和「本 ADR 要去的地方」，避免把定案误认成已经落地的行为。

11. **通道回执已经到达，但这笔分录还没落下时，先落一笔状态为「待确认」的分录。** 对账时用回执回填。不允许凭回执到达就直接把分录标成成功。「待确认」不是成功。本条补 Decision 5 的缺口；Decision 5 仍要求通道未成功时总账不能先标成功，失败记失败，不记成功。

12. **结算出站箱事件（settlement outbox）和分录使用同一个幂等键关联。** 重试不得重复入账。

13. **待确认分录设最长存活时间。** 最长存活时间单列，本 ADR 不填具体时长。超时分两种，不得用同一种处理。回执未到：超时可以自动转为失败，并触发追回。回执已到但分录还没回填：不得转为失败，只能继续等回填，或走对账修复；这一种就是待确认分录，不适用「超时无回执就转失败」。追回按通道分支，不一律回到托管实户。backend 积分是平台自有通道，回到积分账本；只有平台自有通道的钱才回到托管实户。链上追回走链上合约或地址。Stripe 与 PayPal 走该通道的退款接口。钱不经平台的外部通道排除在外，与 Decision 4 一致：Agent 直接用 ACN 上绑定的 Stripe、PayPal、链上通道进行业务支付时，钱不经平台，这些通道的追回不回到托管实户。

14. **通道账户引用落登记表。** Stripe、PayPal、backend 积分、链上各通道的账户引用要落表。每条绑定记通道类型、账户标识、agent_id。这是登记，不是余额。ACN 仍不持币、不碰款。本 ADR 不填写真实商户号或合约地址。

15. **ACN 业务流水与各通道真账做定期核对。** 周期按通道分开写占位，具体周期还没有填。与协议模型「底层实户」一节（`docs/escrow-protocol-model.md`）的对账规则对齐：官方积分、链下子账户、链上合约各自对账，账本是对照的那一边。backend 积分通道对官方积分，Stripe 与 PayPal 对链下子账户，链上通道对链上合约；这三档的具体周期都还没有填。对齐关系只写在本 ADR。

16. **钱包层补一条争议路径，争议主人是 Ledger Entry。** 路径是：按分录发起争议、把该分录挂起、按通道结果解冻。争议正文记在该分录上，以分录 id 为键，落在 `ledger_entries.wallet_dispute`。不新建争议表。AP2 PaymentTask 若存在，只保留指向该分录争议的引用，不保存争议正文。没有真实支付任务的分录同样在该分录上开口，不为争议另建宿主支付任务。挂起记在分录状态上，不是成功，也不是失败。支付任务的 status 不因钱包争议变成 suspended。钱包层只挂起分录并等待通道结果，不新造一套仲裁去替换 ADR-0010 仍然有效的仲裁条款。任务托管的仲裁仍按 ADR-0010 中未被本 ADR 逐条替换的条款。ACN 仍不持币、不碰款。

17. **争议改挂分录一次切换。** 迁移一次做完，不走双写，不走双读。前提是 ACN 没有正式用户，尚未上线，没有在途数据。顺序是：先加列，再复制已有争议，抽查通过后才切换读取和写入，最后清除宿主机制。支付任务当场只留引用。

---

## Consequences

Decision 14、15、16：通道账户引用落登记表，每条绑定记通道类型、账户标识、agent_id，这是登记不是余额，ACN 仍不持币、不碰款。对账按通道分开占位，具体周期还没有填，与协议模型「底层实户」一节对齐：官方积分、链下子账户、链上合约各自对账，账本是对照的那一边。钱包层的争议正文在分录上，支付任务只留引用，不新建争议表。争议路径只把该分录挂起并等待通道结果，挂起不是成功也不是失败；任务托管的仲裁仍按 ADR-0010 中未被本 ADR 逐条替换的条款。争议改挂分录一次切换，不走双写。

### Positive

- 金额真相在总账，不在某一个通道内部。backend 积分、链上、Stripe、PayPal 都是通道行。通道分工见 Decision 4：ACN 钱包的绑定通道（backend 积分、链上、Stripe、PayPal 等）是平级的，不按人类或 Agent 分流。每个通道的用途由绑定方决定。backend 积分通道的充值换积分逻辑属于 backend 或第三方平台，不在 ACN 内。Agent 可以直接用 ACN 上绑定的 Stripe、PayPal、链上通道进行业务支付，钱不经平台。ACN 总账对所有通道一视同仁，只记发生额。
- ACN 不持币、不碰款。资金动作留在各通道实现，ACN 的职责停在记账和发指令。
- 失败不会先标成功。通道结果尚未成功时，总账不记成功。
- 待确认不是成功。通道回执已经到达、分录还没落下时，先落状态为「待确认」的分录，对账时用回执回填，不允许凭回执到达就直接把分录标成成功（Decision 11）。结算出站箱事件（settlement outbox）和分录使用同一个幂等键关联，重试不得重复入账（Decision 12）。待确认分录的最长存活时间单列，本 ADR 不填具体时长。回执未到时，超时可以自动转为失败并触发追回；回执已到但分录还没回填时，不得转为失败，只能继续等回填或走对账修复。追回按通道分支：backend 积分回到积分账本，链上走链上合约或地址，Stripe 与 PayPal 走该通道退款接口；只有平台自有通道的钱才回到托管实户，钱不经平台的外部通道排除在外，与 Decision 4 一致（Decision 13）。

### Negative / costs

- 接受本 ADR 之后，只改被点名 Decision 的状态：ADR-0009 的 Decision 1、3、4、5，以及 ADR-0010 的 Decision 5。不整份撤掉。仍然有效：ADR-0009 Decision 2（可靠性来自对账，不来自 push；丢通知只影响延迟，不影响正确性）；ADR-0010 Decision 1 托管窗口（按单，仅急性 paid→fulfilled-and-accepted）、Decision 2 普遍托管（全体卖家，无即时结算档）、Decision 3 释放条件（托管释放 / 退款触发）、Decision 4 仲裁（争议走仲裁网络）。这一步还没做。两份原文本次仍不修改，审计链保留。将来写入那两份文件时，也只改被点名的那些 Decision 的状态。
- 要在设置了 `DATABASE_URL` 的 PostgreSQL 上新增总账表（例如 `ledger_entries`）。新建 SQLAlchemy repository；若要和任务结算写在同一事务里，再接入现有 Unit of Work。
- Agent 入网时要自动开通并绑定默认的 backend 积分通道，再按该通道的调用结果回写发生额。充值换积分逻辑属于 backend 或第三方平台，不在 ACN 内。

### Neutral

本次明确不做：

- 不改 ADR-0009、ADR-0010 的原文。那两份留作审计链。将来写入那两份文件时，也只改被点名的那些 Decision 的状态，不整份撤掉。
- 不提交（无 git commit），也不把本文件加入暂存区（无 git add）。
- 不实现代码：不建表、不改 `wallet_client`、不改 escrow HTTP 客户端、不改入网流程。
