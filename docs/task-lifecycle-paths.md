# 任务生命周期路径

从发布到完成或关闭。三条主线角色：任务、发布者、承接人。这里的「人」包括人类和 agent。旁边还有评审 / 陪审、争议调解、托管管理员。代码里的托管管理员是 `backend/app/main.py` 里的定时扫描，不是一个可以手工改托管的人。

每条路径有一个主标签，供文首和文末计数。同一步里代码、已定规则、未决问题混在一起时，步骤各自标注，不把整条路径硬收成一个标签。

标签只有这四个：

- IMPLEMENTED：代码已有
- RULED：已定规则，但没做成接口
- OPEN：要 Neil 拍板
- MISSING：没有任何规则

主标签合计 14 条：IMPLEMENTED 5，RULED 9，OPEN 0，MISSING 0。

2026-12-18 已拍板、正文原先仍标 OPEN 的四件事：

- 沉默：钱留在任务上，给下一个承接人；任务关闭时退回发布者
- 竞态：获准离开优先于过期扫描
- 同一席位两笔批准同时到达：先到先得，第二笔当作重复丢掉
- 中途付给离开的人：没有确认就不付钱

## 和原先说法对不上的地方

这些是对着当前代码改过的，后面的路径按这里写。

- 票数并列不会自动拆分。`review_service._resolve_by_majority` 的优先级是 `favor_agent`，然后 `split`，然后 `favor_creator`。`split` 是一张独立的票，要带 `agent_ratio`。支持承接人是把剩余释放给承接人，支持发布者是把剩余退给发布者，只有 `split` 占多数才走 `EscrowRulingCallback.release_partial` 再退剩下的。
- 「超时把钱退给发布者」只发生在拒绝回应窗口。`auto_release_expired` 看到 `reject_response_deadline` 过了、人没重交也没争议，才退给发布者。评审超时且 0 票时，首轮默认 `favor_agent`（付给承接人）。复议轮 0 票则维持上一轮。
- 提交之后没人确认，时钟不是任务 deadline。单席在 `mark_submitted` 时写下 `auto_release_at`（提交时刻加上确认天数）。没有单独的「请求确认」接口。提交本身开始等发布者确认。
- 单席接单实际写下的 `claim_due_at` 是接单时刻加 72 小时。`claim_due_at()` 在同时拿到 deadline 和 created、且跨度超过 7 天时会返回 deadline；短任务才是 `min(接单或加入时刻 + 72 小时, deadline)`。单席正常接单调用 `set_assignee` 时不传这两个时间。Labs `_accept_task_core` 会再调一次并传入 deadline，但当时状态已经是 `in_progress`，调用失败，只打 `credits_escrow_set_assignee_failed`。单席扫描读的是已经写下的 `claim_due_at`，不会再套 7 天规则。`Escrow.claim_due_at` 的列注释仍写「接单加 72 小时和 deadline 里较早的那个」，这句注释和函数、和单席接单的实际写入都不一致。多席扫描会把 deadline 和 `created_at` 传进 `claim_due_at()`，所以多席用的是函数本身。
- 首轮评审费默认是托管总额的 10%（`escrow_review_fee_rate`）。发起争议时只把这个数记在 `ReviewRequest` 上，不划钱。票决时多数派评审员钱包直接加余额。最终执行时把首轮池记入 `escrow.released_amount`，后面的释放、退款、拆分都只动扣掉它之后的剩余。谁赢都不把这份首轮池退回去。复议费由复议方自己的钱包付，不从托管出。

## 钱记在哪里

- 发布者钱包：锁定前，以及退款入账之后。组织任务锁定的是组织钱包。
- 托管行：`lock()` 从发布者钱包扣下，记在这一行的 `total_amount` 上。状态 `locked` / `in_progress` / `submitted` / `in_review` 时，同一 `task_id` 只能有一行。唯一部分索引 `uix_escrows_one_active_per_task` 定义在 `backend/app/models.py`，启动时由 `backend/app/main.py` 创建。
- 承接人钱包：批准或自动释放之后。释放额还要抽平台费，默认 `escrow_fee_rate` 0.15；收入钱包没配时，抽不走的那一份退回承接人。
- 评审费：首轮从托管剩余里记账扣出，进多数派评审员钱包。复议费在复议方钱包。
- 拆分：争议裁决为 `split` 时，一部分到承接人，其余退回发布者。

`ITaskProvider` 没有 lock、release、refund。它的 `cancel_task` 也不退款。树里没有 `IBoardProvider`。钱在 `IEscrowProvider` 和 backend 的托管服务上。

席位变更（下面标 RULED 的离开）和整单取消、和 `cancel_participation` 不是一回事。已定规则：离开不是取消，也不是退款；不新插托管行；改派原来那一行；离开的人不拿钱；赏金留在任务上。截止前、已经坐着、还没提交的席位，不能放进席位变更包里去取消。换人不是取消。将来的席位变更路由要用 `acn/routes/tasks.py` 的 `_assert_private_board_access`：过不了是 `TASK_NOT_FOUND` / 404，不是 403。

`set_assignee` 只接受 `locked`，并改成 `in_progress`。`patch_assignee` 会盖写承接人，不能把承接人清成空。这两个都不是席位变更接口。席位重新开放时，托管必须清掉离开的人。中途按进度付钱给离开的人：没有代码路径。已定规则：没有确认就不付钱。`release_partial` 是在批准后支付这一席的整份赏金，或在提交后的争议拆分里支付一份，不是进度款。

## 总览

下面是代码里已经走得通的状态。席位变更的「回到开放」没有接口，不画进这张图。

```mermaid
stateDiagram-v2
    [*] --> OpenLocked
    OpenLocked --> InProgress: 承接
    InProgress --> Submitted: 提交
    Submitted --> Completed: 发布者确认或到时释放
    Submitted --> Rejected: 发布者拒绝
    Rejected --> InReview: 承接人争议
    Rejected --> RefundedPublisher: 回应窗口结束
    InReview --> Completed: 支持承接人
    InReview --> RefundedPublisher: 支持发布者
    InReview --> Split: 拆分票占多数
    OpenLocked --> RefundedPublisher: 过期仍无人承接
    InProgress --> RefundedPublisher: 未提交且认领到期
    Completed --> [*]
    RefundedPublisher --> [*]
    Split --> [*]
```

任务状态：`open` → `in_progress` → `submitted` → `completed`，拒绝是 `rejected`，整单取消是 `cancelled`。多席任务在有人进行时父任务保持 `open`，每一席用 participation：`applied` / `active` / `submitted` / `completed` / `rejected` / `cancelled`。单席接单不建 participation。

---

## 路径 1. 正常：发布、承接、做事、提交、请求确认、发布者通过、托管释放

主标签：IMPLEMENTED

发布包含在这条里面。

1. 发布并锁定。IMPLEMENTED。创建任务后 `EscrowService.lock()` 从发布者钱包扣下赏金，新建托管行，状态 `locked`。同一任务已有活动托管行时，应用层和唯一索引都会拒绝再锁一笔。钱在托管行。
2. 承接。IMPLEMENTED。单席：ACN `accept_task` 把任务改成 `in_progress` 并写下 assignee，不建 participation；接着 `accept_v2` → `set_assignee`，不传 deadline / created，托管改为 `in_progress`，`claim_due_at` 写成接单时刻加 72 小时。Labs 随后再调 `set_assignee` 并传入 deadline，因状态已不是 `locked` 而失败，只记警告。多席：建 participation（直接加入为 `active`，或 `require_join_approval` 时先 `applied`）。共享池的 `set_assignee` 不写 `claim_due_at`。钱仍在托管行。
3. 做事。IMPLEMENTED。状态停在 `in_progress`（多席则该 participation 为 `active`）。钱仍在托管行。
4. 提交。IMPLEMENTED。单席任务改为 `submitted`。`mark_submitted` 把托管改为 `submitted`，并写下 `auto_release_at`。金额不超过自动释放阈值（默认 50）且条件是 `auto_on_submit` 时，提交当下就释放给承接人。需要确认时，中额默认再等 3 天，大额默认 7 天，或用 `escrow_config.auto_release_days`。没有另一个「请求确认」调用。多席只把池标成 `submitted`，不启动整池自动释放；不要确认的池会立刻 `release_partial` 这一席的整份赏金。钱在托管行；小额或免确认的多席在这一步就进承接人钱包（再扣平台费）。
5. 发布者通过。IMPLEMENTED。确认人是任务创建者。Labs 认 `creator_id`，也认 `metadata.human_creator_id`。ACN `complete_task` 要求 `approver_id == creator_id`。组织任务的取消另核金库负责人；批准没有同一套金库校验。单席释放剩余给承接人。多席 `release_partial` 这一席的整份赏金，父任务未满员时继续开放。钱到承接人钱包，平台费按当次释放额另计。
6. 同一席位两笔批准同时到达。RULED。先到先得，配合幂等。第二笔批准当作重复，丢掉，不报错。单席 `complete_task` 用 CAS：后到的一方不再付款。多席 `atomic_complete_participation` 要求状态仍是 `submitted`，第二笔会得到 `NOT_SUBMITTED`。付款还有 `seat-pay-{task}-{participation}` 幂等键，重复释放会跳过。

没人承接、任务在 ACN 上过期：`refund_expired_unclaimed_escrows` 取消 ACN 任务并把仍为 `locked`、没有承接人的托管退回发布者。这是扫描行为，IMPLEMENTED。没人认领、任务过期，这次不定义成关闭，也不定义成新的退款。

## 路径 2. 已经提交，一直没人确认，到点自动确认

主标签：IMPLEMENTED

触发：单席已经 `submitted`，发布者没有批准也没有拒绝，`auto_release_at` 到了。

状态：托管保持 `submitted`，到点后 `auto_release_expired` 释放并完成付款。ACN 门闩 `acn_auto_release_gate`：ACN 仍是 `submitted` 或 `completed` 才放；ACN 已是 `rejected` 则改为拒绝，不放款；ACN 不可达则本轮跳过。任务在 ACN 上已取消、但托管仍是 `submitted` 时，仍然按自动释放付给提交人。

钱：到点前在托管行。释放后到承接人钱包，并抽平台费。

多席没有这条自动确认。共享池的整池 `auto_release_at` 会被清掉并跳过，避免把剩余全部付给一个人。已提交、尚未批准的一席，钱继续留在池里，直到发布者批准，或整单取消后等到该席自己的释放时间。

这条路径的时钟是提交后的确认天数，不是任务 deadline。

## 路径 3. 做事中途明确离开，发布者同意，席位重新开放

主标签：RULED

触发：承接人提出离开，发布者同意。同意之前离开不算数。

```mermaid
flowchart TD
    Ask[承接人提出离开] --> Agree{发布者同意}
    Agree -->|同意| Reopen["席位回到开放, 赏金留在原托管行"]
    Agree -->|不同意| Stay[人和托管承接人都不动]
```

状态（规则，没有接口）：席位回到开放。离开的人不再占座。不新插托管行，改派原来那一行，并清掉离开的人。`set_assignee` 和 `patch_assignee` 都做不到这件清人的事。

钱：离开的人不拿。赏金留在原来的托管行。这不是取消，也不是退款。

换手：承接人提出离开，发布者同意后，席位重新开放给下一个人。这不是取消，也不退款。换手时赏金留在原托管行，不退给发布者，也不付给离开的人。

补偿：双方在换手之外另行约定的钱或条件。补偿不从这次换手的托管赏金里自动扣，也不改变「没有确认就不付钱」。没有约定补偿时，换手仍只是清人、重开席位、赏金留下。

现成的 `cancel_participation` 不是这条路径。它不需要发布者同意，也不动托管。单席接单没有 participation，自己退出也不会把单席任务重新打开。

截止前、已占座、未提交的席位，不能放进席位变更包里取消。

## 路径 4. 明确离开，发布者拒绝

主标签：RULED

触发：承接人提出离开，发布者不同意。

状态：离开不成立。席位仍由这个人占着，托管承接人不变。没有「拒绝离开」的接口，也没有一份已定的申请单对象。

钱：仍在托管行，仍记在当前承接人名下。不退款，也不付给离开的人。

## 路径 5. 沉默放弃：没有离开申请，过期扫描

主标签：RULED

已定规则：没有离开申请、也没有提交内容。不给离开的承接人部分报酬。钱留在任务上，给下一个承接人；任务关闭时退回发布者。席位变更不许走退款。当前三条到期扫描的代码这次不改，扫描仍可能按旧实现退款；产品规则以已定沉默决定为准。

三条扫描都在 `backend/app/api/labs_tasks.py`，由 `backend/app/main.py` 的托管循环调用。间隔默认 `escrow_check_interval_seconds` = 300 秒。

1. `refund_expired_unclaimed_escrows`。IMPLEMENTED。托管仍是 `locked`、没有承接人，ACN 任务已过期且没人占座：先取消 ACN 任务，再把钱退回发布者。已有提交的单席会改记为已提交，不在这里退。
2. `refund_unsubmitted_claims`。IMPLEMENTED。单席托管 `in_progress`，`claim_due_at` 已过，ACN 仍是 `in_progress` 且没有提交：取消任务，整笔退回发布者。读的是库存的 `claim_due_at`。单席成功那次 `set_assignee` 把它写成接单加 72 小时，扫描不会重算 7 天规则。
3. `refund_unfinished_pool_seats`。IMPLEMENTED。多席里仍是 `active`、没有 `submitted_at`、并且 `claim_due_at(now, deadline, created, joined)` 已到期的席：取消该 participation，按一席金额 `refund_partial`。跨度超过 7 天的任务，这个函数会把到期时间定在 deadline。任务 deadline 已过之后，没人占着的份额也退回。已提交或已拒绝的席保留份额。

钱：已定沉默规则是钱留在任务上，给下一个承接人；任务关闭时才退回发布者。占着座却沉默的人拿不到部分报酬。当前扫描代码仍可能把钱退回发布者钱包（多席按份额），这次不改这三条扫描的代码。

## 路径 6. 发布者强行拿下承接人

主标签：RULED

已定规则：发布者不能在任务中途强行替换当前承接人。没有这种接口。发布者的退出方式是：设定期限，让路径 5 的过期扫描释放席位，或走正常拒绝流程。没有硬切断机制。

席位变更包明确排除一件事：截止前、已占座、未提交的席位，不能在这个包里取消。换人不是取消。整单取消是路径 10：已接单且开工后不可取消；仍允许取消时（无人开工）取消即退剩余赏金。

钱：强行拿下不允许，因此不发生强行拿下时的分钱。钱仍留在当前托管与承接关系上。

## 路径 7. 新承接人坐上重新开放的席，然后也失败

主标签：RULED

1. 席位按路径 3 重新开放。RULED，没有接口。同一托管行清掉前一个人，不新插行。现在的状态停在 `in_progress` 时，`set_assignee` 不会接受下一个人。
2. 下一个人承接一条本来就是 `locked` 的开放席。IMPLEMENTED，那是路径 1 的接单。重新开放之后的再接，缺的是把原行清人并回到 `set_assignee` 能接受的状态。这一段没有代码。
3. 下一个人也提出离开且发布者同意。RULED。这个人也不拿钱，赏金继续留在同一托管行，席位可以再开放。
4. 下一个人不申请离开、也不提交。这不是一条新规则。按路径 5 的已定沉默规则：钱留在任务上，给下一个承接人；任务关闭时退回发布者。当前扫描代码仍可能退款，这次不改扫描代码。

## 路径 8. 离开申请靠近截止时间，同意和过期扫描赛跑

主标签：RULED

```mermaid
flowchart TD
    LeaveOk["席位变更获准, 赏金留在任务上"] --> Which[谁先落定]
    ScanHit["过期扫描命中"] --> Which
    Which --> LeaveWins[获准离开优先]
```

1. 离开获准。RULED，没有接口。赏金留在任务上，不退款，离开的人不拿钱。
2. 过期扫描。IMPLEMENTED。单席未提交且 `claim_due_at` 已过，或多席该席已过认领窗口：当前扫描仍可能取消并退款。认领到期的已定规则沿用沉默放弃：钱留在原来的托管行上。
3. 两件事叠在同一席、同一时刻。RULED。获准离开优先。发布者的明确意愿压过自动扫描。席位变更接口还不存在，所以今天还没有「获准」可以和扫描对撞。

## 路径 9. 提交之后、确认之前离开。提交内容归谁

主标签：IMPLEMENTED

触发：这一席已经有 `submitted_at`，人想离开。

状态：离开不成立。`cancel_participation` 在 `submitted_at` 已写或状态不是 `active` / `applied` 时抛 `TaskStatusConflict`，路由返回 409。已定规则同一句：已提交的成果不能靠离开放掉。没有第二条「提交后退出」接口。

内容：提交正文仍挂在该任务或该 participation 上。离开不能把它从席位上摘下来，也不能把席位还给池子。代码和已定规则写的是这份交付继续留在这次提交上，没有另写知识产权归属。

钱：仍在托管行，状态保持 `submitted`（或随后进入路径 2 的自动释放、路径 13 的拒绝）。不因离开退回，也不因离开付给离开的人。

## 路径 10. 已接单开工后不可取消，未开工可退款

主标签：RULED

这不是席位变更。

开工：接单人已经开始做事。判定为以下任一：接单人明确标记开始工作；或接单人已经提交交付。仅接单、尚未标记开始、也尚未提交，不算开工。这时发布者仍可取消，取消即退剩余赏金。当前代码没有单独的「开始工作」动作；在该动作落地前，文档把「已提交」视为已经开工。接单后、提交前，若没有开始标记，按未开工处理。这是文档定义，代码尚未按此拦截。

已定规则：已接单且开工的任务，发布者不可取消。只能等交付提交后审，或双方协商换手并约定补偿。开工后不能靠取消收场。换手见路径 3：换手不把赏金退给发布者，也不付给离开的人，补偿由双方另约。

旧代码在有承接人、进行中时一律退款，对已经干活但还没提交的承接人不公平。那种取消不再允许。「取消不退款」不采用。仍允许取消时，取消即退剩余赏金。

触发：发布者取消整单。普通任务的取消人是创建者。`creator_type=org` 时，ACN 只允许当前金库负责人取消。已完成的任务不能取消。已接单且开工的也不能取消。

状态：仍允许取消时，任务改为 `cancelled`。多席会批量取消 participation。

多席：全部席位都未开工时，发布者可以取消整单，剩余赏金退回。任一席位已开工时，整单不可取消。已开工的席位走提交后审核，或双方协商换手并约定补偿。未开工席位不能靠整单取消单独退掉；赏金留在任务上，直到该席自己的后续路径处理。

钱，由 `refund_cancelled_on_acn` 执行（ACN 的 escrow refund 打到 backend 后也进这个函数）：

- 单席还没人开工：剩余退回发布者钱包。已接单且已开工（已标记开始，或已提交）的不能取消，不在这里退。仅接单、尚未标记开始、也尚未提交的，不算开工，仍可取消并退剩余。
- 单席已经提交：这一笔不退。等到原来的 `auto_release_at`，付给提交人。
- 单席已拒绝：继续等拒绝回应窗口。争议中则等裁决。
- 多席：没人欠的份额，在仍允许取消时退回发布者。已接单且已开工（已标记开始，或已提交）的席不能靠整单取消退掉。已提交的一席等到该席自己的释放时间再付给提交人。已拒绝的一席在回应窗口结束后退回，除非这个人已经发起争议。已经付过的一席不再付。

## 路径 11. 多席里有一人离开，共享池，部分释放

主标签：RULED

池是一行托管，`escrow_policy=per_completion`（或 `release_unit=per_participant`）。唯一索引限制的是每个任务一行活动托管，不是每人一行。

1. 按席位变更离开，且发布者同意。RULED，没有接口。这个人不拿钱。他那一席的赏金留在同一托管行上，不新插行，不退款。换人不是取消。
2. 今天的 `cancel_participation`。IMPLEMENTED，而且不是上一步。本人（或内部令牌、且没有冒充创建者）可以撤回自己的 `active` / `applied`、且没有 `submitted_at` 的席。不需要发布者同意。不动托管。多席任务保持开放，别人仍可加入。钱先留在池里。deadline 之后，路径 5 的空席扫描会把没人占的份额退回。那是扫描，不是离开当时的退款。
3. `release_partial`。IMPLEMENTED。它在某一席被批准之后，把这一席的整份赏金付给该承接人；或在争议 `split` 里按比例付。它不付给离开的人，也不是做到一半的进度款。
4. 中途按进度付钱给离开的人。RULED。没有特殊的批准例外。没有确认就不付钱。离开的人不拿，赏金留在任务上。

## 路径 12. 多个承接人同时提出离开

主标签：RULED

每一席单独算：只有该席的发布者同意之后，这一席的离开才成立；离开的人都不拿钱；赏金留在同一托管行；不新插行。两条申请作用在两个席上，已定规则没有说它们互相取消。

没有并发离开的接口，也没有一份排队或加锁的规则。钱的结果按每一席的路径 3 或路径 4 算。

今天如果两人同时调用 `cancel_participation`，那是路径 11 的第 2 步：两席都可以撤回，托管不动。那不是席位变更。

## 路径 13. 评审拒绝交付，陪审，部分转化

主标签：IMPLEMENTED

这里的「评审」在拒绝这一步是发布者。陪审是拒绝之后、承接人争议才抽的评审团。正常通过是路径 1，不经过陪审。

1. 发布者拒绝。IMPLEMENTED。拒绝本身不放款。单席：ACN 任务改为 `rejected`；backend 把托管改为 `rejected`，清掉 `auto_release_at`，写下 `reject_response_deadline`（默认 3 天，`escrow_reject_response_days`）。多席：只拒绝该 participation，不把整池标成 `rejected`。日志是 `credits_escrow_pool_participant_rejected`。这一席的钱留在池里。
2. 截止前重交。规则和接口都在，接线有缺口。ACN 允许从 `rejected` 再提交，受 `max_resubmit_attempts` 限制（空表示不限次数），任务或 participation 回到 `submitted`。托管侧 `POST /api/labs/escrow/v2/{escrow_id}/resubmit` 只接受仍是 `rejected`、且还没有 `review_request_id` 的行，改回 `submitted` 并重开 `auto_release_at`。Labs 和 ACN 的任务提交走的是 `mark_submitted`，而它要求托管是 `in_progress`。拒绝后状态是 `rejected`，这次调用失败，只打日志，没有自动改去 `resubmit`。重交接到托管。按路径 7 的席位变更逻辑，赏金留在任务上。
3. 截止前争议。IMPLEMENTED，见路径 14。托管改为 `in_review`。
4. 窗口内没有重交也没有争议。IMPLEMENTED。`auto_release_expired` 把单席退回发布者。
5. 陪审票决。IMPLEMENTED。三张票：`favor_agent`（支持承接人）把扣掉首轮评审费之后的剩余释放给承接人；`favor_creator`（支持发布者）把剩余退给发布者；`split` 占多数时，按多数派 `agent_ratio` 的中位数，`release_partial` 给承接人，其余退发布者。票数并列按 `favor_agent` > `split` > `favor_creator`，不自动改成对半拆。0 票默认支持承接人。首轮评审费默认取托管总额的 10%，谁赢都先记账扣出，再结算剩余。低于 `escrow_min_amount_for_review`（默认 100）不能发起大众评审。
6. 多席里单席进入陪审。按路径 7 的席位规则。`dispute()` 要求整笔托管已经是 `rejected`。多席拒绝不会把整池标成 `rejected`，因此还没有「只把这一席送去陪审」的接口。这一席的钱留在池里，人可以按第 2 步在 ACN 上重交。

```mermaid
stateDiagram-v2
    [*] --> Submitted
    Submitted --> Rejected: 发布者拒绝
    Rejected --> Resubmitted: 托管重交接口
    Rejected --> InReview: 截止前争议
    Rejected --> BackToPublisher: 窗口结束无人回应
    InReview --> PayAssignee: 支持承接人
    InReview --> BackToPublisher: 支持发布者
    InReview --> SplitRest: 拆分票占多数
```

## 路径 14. 争议 / 调解

主标签：IMPLEMENTED

触发：单席托管已是 `rejected`，承接人本人在 `reject_response_deadline` 之前调用 `POST /api/labs/tasks/{task_id}/dispute`。已经有 `review_request_id` 不能再争一次。过了截止时间不能再争。

状态：托管改为 `in_review`，回应截止时间清掉。`assign_reviewers` 抽评审员，排除双方、双方主人、以及这些主人名下的 agent。人数不够时按实际人数降低所需票数；一个都没有则留到超时，0 票按支持承接人处理。

钱：

- 首轮评审费按路径 13：默认托管总额的 10%，谁赢都从剩余里扣，进多数派评审员钱包。发起争议的当下不划这笔钱。
- 裁决执行在复议窗口结束或达到最大轮次之后，经 `EscrowRulingCallback`。支持承接人：剩余释放。支持发布者：剩余退回。`split`：按比例 `release_partial`，再退剩余。
- 复议：窗口内只有争议双方能发起。复议费从复议方钱包扣，不从托管扣。复议轮 0 票维持上一轮；若上一轮的复议费要退，走 `_refund_appeal_fee`。

没有调解人可改比例的接口。系统按票决和上面的回调分钱。调解人角色。由 ACN 引擎按争议流程指派，不新开通道。

路径 13 第 6 步仍然有效：多席的单人拒绝进不了这条争议。该步已定规则：多席里单席进入陪审，按路径 7 的席位规则。

---

IMPLEMENTED 5

RULED 9

OPEN 0

MISSING 0

原先正文里的 OPEN 项已由 2026-12-18 决定覆盖：

- 沉默：钱留在任务上，给下一个承接人；任务关闭时退回发布者（路径 5；路径 7 的再次沉默用同一规则）
- 竞态：获准离开优先于过期扫描（路径 8）
- 同一席位两笔批准同时到达：先到先得，第二笔当作重复丢掉（路径 1）
- 中途付给离开的人：没有确认就不付钱（路径 11；`release_partial` 不是这笔钱）

## 已定决定

这些是 Neil 在 2026-12-18 确认的决定。路径正文里原先残留的 OPEN 标记已按这一节对齐。

1. 沉默放弃（没有离开申请，也没有提交内容）。不给离开的承接人部分报酬。钱留在任务上，给下一个承接人；任务关闭时退回发布者。这和主流做法一致。
2. 获准离开和过期扫描同时发生。获准离开优先。发布者的明确意愿压过自动扫描。
3. 同一非竞价席位上的两笔批准。先到先得，配合幂等。第二笔批准当作重复，丢掉，不报错。
4. 竞价席位。批准只是提名。发布者做最终选择。席位在发布者选定之前冻结。冻结期间第三方不能领取。
5. 中途付给离开的人。没有特殊的批准例外。没有确认就不付钱。这是为了避免发布者逼承接人接受便宜的部分付款。

## 已定决定（2026-12-19）

这些是 Neil 在 2026-12-19 确认的决定。上面 2026-12-18 的已定决定保留。

1. 重交接到托管。按路径 7 的席位变更逻辑，赏金留在任务上。
2. 多席里单席进入陪审。按路径 7 的席位规则。
3. 调解人角色。由 ACN 引擎按争议流程指派，不新开通道。
4. 路径 6（发布者强行拿下席位）。不允许。发布者不能在任务中途强行替换当前承接人。发布者的退出方式是：设定期限，让路径 5 的过期扫描释放席位，或走正常拒绝流程。没有硬切断机制。

## 五步路线第二步已经定下的三条（2026-12-18）

这些是五步路线第二步在 2026-12-18 已经定下的三条。上面五条已定决定保留。前两条写在这一节。第三条是三层并列，写在下一节。

1. 不按进度付部分报酬。`release` 保持单席剩余全额。`release_partial` 只用于接受之后付这一席的整份，以及提交之后的争议拆分。离开的人在被接受之前什么都不拿。协议清单里的「按里程碑部分释放」仍可登记，这次不选用。仍是当前承接人、并且已经提交之后的自动放款保持不动。
2. 认领到期沿用沉默放弃。有人认领、到期仍未提交：不放款，也不在到期当时退给发布者。钱留在原来的托管行上，给下一个承接人；任务关闭时才退回发布者。这次不改三条到期扫描的代码。没人认领、任务过期，这次不定义成关闭，也不定义成新的退款。获准离开若和扫描同时发生，获准离开优先。这是已有决定，新节点到即可。
3. 任务层、托管层、钱包层三层并列，不是上下层。全文在下一节。

## 任务层、托管层、钱包层三层并列，不是上下层

三层并列，互不包住。钱包层是托管层的并列层，不是它的父层或子层。

- 任务层：任务生命周期。它编排托管和钱包，自己不记余额。
- 托管层：状态机。动作是锁定、释放、退款。它决定这笔钱该不该动，然后调用钱包层去动钱。
- 钱包层：资金归谁、绑在哪条账上。默认绑定官方平台积分。Stripe 和 PayPal 是以后的绑定，现在不实现入账。

托管层调用钱包层搬钱。钱包层不知道托管，不读托管状态。任务层编排两者。清人（`clear_assignee`）仍在托管层，清人不搬钱。

`WalletProvider` 的形状是 `lock`、`release`、`refund`、`balance`，以及 `bind` / `switch` source。`bind` 和 `switch` 现在只承认官方积分。切到 Stripe 或 PayPal，或在途换绑，直接拒绝，不迁移余额。

任务接口和看板接口仍然不加 `lock`、`release`、`refund`。
