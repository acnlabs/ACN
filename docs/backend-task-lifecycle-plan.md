# 后端任务生命周期实施计划

日期：2026-12-18。

只做后端。不改 Python 的同时落地本文件；本文件是实施顺序。不改 `ITaskProvider`（不加 lock / release / refund）。不加 `IBoardProvider`。不把席位份额写回 ACN 的 Task。不提交、不推送。

决定来源是 `docs/task-lifecycle-paths.md` 文末「已定决定」（Neil，2026-12-18）。路径正文与那一节不一致时，以那一节为准。这里不重开那五条，也不另加产品规则。超时、文案、HTTP 路径与字段名凡未写进决定的，标为**未定**，并给出仍能执行决定的最小接口。

钱留在 `backend/app/services/escrow_service.py`。任务状态与 404 门闩留在 ACN。

## 已定决定（不重开）

1. 沉默放弃：没有离开申请，也没有提交。不给离开的人部分报酬。钱留在任务上，给下一个承接人；任务关闭时退回发布者。
2. 获准离开和过期扫描同时发生：获准离开优先。发布者的明确意愿压过自动扫描。赏金留在任务上。扫描响了也不退款。
3. 同一非竞价席位上的两笔批准：先到先得，加上幂等。第二笔是重复，丢掉，不报错。
4. 竞价席位：批准只是提名。发布者做最终选择。选定之前席位冻结。冻结期间第三方不能领取。
5. 中途付给离开的人：没有特殊批准例外。没有确认就不付钱。这是为了挡住发布者把承接人压进一笔便宜的部分付款。

相关规则：发布者强制换人必须写明理由，钱仍按已定规则（离开的人不拿、赏金留下、不是退款），不能单方面退回发布者。取消整单是另一条路径。私密板访问用 ACN 已有的 `_assert_private_board_access`（`acn/routes/tasks.py`），不过是 `TASK_NOT_FOUND` / 404。不加会暴露「任务存在」的 403。

## 已核对的代码事实

这些和当前文件一致。实施时按这里认，不要按列注释认。

- 单席接单写下的 `claim_due_at` 是接单时刻加 72 小时。成功的那次是 `backend/app/api/labs_escrow.py` 的 `accept_escrow_v2`：它调用 `set_assignee` 时不传 deadline、也不传 created。`set_assignee`（`escrow_service.py`）只在状态为 `locked` 时写入，非共享池才写 `claim_due_at`。Labs `_accept_task_core`（`backend/app/api/labs_tasks.py`）会再调一次并传入 deadline 与 `created_at`，此时状态已是 `in_progress`，`set_assignee` 抛 `ValueError`，只记 `credits_escrow_set_assignee_failed`。那一次不改到期时间。`claim_due_at()` 的 7 天分支要同时拿到 deadline 和 created；单席扫描读的是已经写下的列，不会重算。本计划**不改**这个到期时刻。决定没有改窗口。
- 多席不把 `claim_due_at` 写在托管行上。`refund_unfinished_pool_seats` 里 `_seat_is_due` 把任务 deadline、`created_at` 和 participation 的 `joined_at` 传进 `claim_due_at()`，所以 7 天规则用在多席扫描上。
- `cancel_participation`（Labs 代理，以及 ACN `task_service.cancel_participation`）不动托管，也不是发布者同意的离开。单席接单没有 participation。今天没有席位放回的路由。
- `set_assignee` 只接受 `locked`，并改成 `in_progress`。`patch_assignee` 会盖写承接人，不能把承接人清成空，也不改状态。两个都不是换人。
- 同一任务最多一行活动托管。部分唯一索引 `uix_escrows_one_active_per_task` 在 `backend/app/models.py` 的 `Escrow.__table_args__`，谓词是 `status IN ('locked', 'in_progress', 'submitted', 'in_review')`。启动时由 `backend/app/main.py` 在 PostgreSQL 上创建。SQLite 忽略该索引，应用层 `EscrowService.lock()` 另有一道检查。`rejected` / `released` / `refunded` / `expired` 不在谓词里。
- 三条扫描由 `backend/app/main.py` 的托管循环调用（`refund_expired_unclaimed_escrows`、`refund_unsubmitted_claims`、`refund_unfinished_pool_seats`）。三者今天都在到期时退款。间隔是 `escrow_check_interval_seconds`（默认 300 秒）。每条都先 `get_escrow(..., for_update=True)`，也就是托管行 `SELECT … FOR UPDATE`。
- `release_partial` 今天有两类用法：批准之后付这一席的整份（`labs_tasks.review_task`、`_settle_pool_submission`、`acn_webhooks._release_approved_pool_seat`），以及提交之后争议 `split`（`ruling_callback.py`）。它不是进度款。内部路由 `POST /api/labs/escrow/v2/{escrow_id}/release_partial` 对重复幂等键返回 409。那是内部补偿接口，不是批准接口。
- 付款幂等：`seat_pay_key` = `seat-pay-{task_id}-{participation_id}`（`labs_tasks.py`）。`participation_already_paid` 认一组旧前缀。`review_task` 捕到 `DuplicateReleaseError` 后不再付款。webhook `_release_approved_pool_seat` 同样直接返回。单席 `release_single_seat_approved_on_acn` 在 `released` / `refunded` 时直接返回。
- 第二笔批准的报错在状态机，不在付款。单席并发：`complete_task` 的 CAS 输家返回当前任务，不报错，也不再付款。单席顺序重试：任务已不是 `submitted` 时 `Task.complete()` 抛 `ValueError`，ACN `review_task` 返回 400。多席 `atomic_complete_participation` 在状态不是 `submitted` 时抛 `NOT_SUBMITTED`（Postgres）或 `Participation is not in submitted status`（Redis），路由同样 400。Labs `review_task` 用 `raise_for_status` 把这个 400 交给调用方。直连 ACN 的客户端仍会看到 400；本计划只改 Labs 这一跳。
- 竞价席位不存在。`require_join_approval` 是入席申请：`approve_applicant` 会直接把申请人写成 assignee，并取消其他 `applied`。那不是「提名，再由发布者最终选择」。
- 整单取消的退款在 `refund_cancelled_on_acn`，由 ACN `task.cancelled` 进 `acn_webhooks._handle_task_cancelled`。已提交的单席不在这里退，等到原来的自动释放。已接单且开工后发布者不可取消；仍允许取消时（无人开工）才退剩余赏金。这条路径按路径 10 的新规则改，不保持旧的「进行中一律退款」。
- 私密板：ACN `_assert_private_board_access` 在 `subnet_slug` 以 `board:` 开头且调用者不是成员时抛 404 `TASK_NOT_FOUND`。成员查询打到 backend `POST /admin/labs/boards/{board_id}/access`。Labs 读任务时 `_assert_task_visible` / `_can_view_task_board` 对私密板也是 404。非板子的私有子网今天仍可能 403（「Private task access required」）；新路由不新增这种 403。
- `ITaskProvider`（`acn/core/interfaces/task_provider.py`）的方法是 create / get / list / join / submit / review / cancel。`cancel_task` 不退款。树里没有 `IBoardProvider`。

## 未定（全计划共用）

决定没有写这些。步骤里用到的地方会再点一次。

- 超时、SLA、提醒次数、界面文案。
- 新路由的 URL、请求字段名、离开标记的列名、席位账 JSON 的键名。
- 空任务过了 deadline 之后，由谁把整单标成关闭。关闭之前钱留在托管行。
- 竞价冻结时，只打 ACN、不经 Labs 的 `accept`：backend 能拒绝的是托管指派。ACN 今天在 `escrow_accept_failed` 里只打日志，不回滚 assignee。ACN 要不要改成失败即回滚：未定。不在这里改 `ITaskProvider`。
- 进行中检查挂起时，`claim_due_at` 停不停。最小行为是不停。

最小接口的共同点：新状态写在**这一行托管**上，用托管行 `FOR UPDATE`。不新插活动托管行。不调用 `refund` / `refund_partial`，除非走的是已经存在的整单关闭（`refund_cancelled_on_acn`）或已经存在的争议拆分。

---

## 步骤

A 的五条规则各一步，顺序是：步骤 1（决定 5）、步骤 2（决定 3）、步骤 5（决定 4）、步骤 6（决定 1）、步骤 7（决定 2）。步骤 4 是离开获准标记，决定 1 和决定 2 依赖它，它本身不是第六条产品规则。D 是步骤 3。E 与步骤 7 是同一步。B 是步骤 8。C 是步骤 9。

### 步骤 1. 没有确认就不付钱（决定 5）

**今天有什么**

- `backend/app/services/escrow_service.py`：`release_partial` 按调用方给的金额付款。它不识别「进度」或「离开」。
- 整席：`backend/app/api/labs_tasks.py` 的 `review_task`、`_settle_pool_submission`；`backend/app/api/acn_webhooks.py` 的 `_release_approved_pool_seat`。金额是这一席的整份（池用 `per_completion_amount`，或评审路径上的 `reward`）。
- 争议拆分：`backend/app/services/ruling_callback.py` 在 `resolution == "split"` 且交付已经进入评审之后调用 `release_partial`。
- `backend/app/api/labs_tasks.py` 的 `cancel_participation` 只转发 ACN，不付款。
- 没有进度款路由。

**要改什么**

不新增路由，不加「按进度付给出走人」的参数，也不放宽 `release_partial`。`release_partial` 保持两件事：承接被接受之后付这一席的整份；提交之后的争议拆分。`ruling_callback.py` 的拆分保持原样。

后面的清人、沉默、强制换人、检查里的退出，都不得调用 `release` 或 `release_partial`。内部 `release_partial` 的 409 留在补偿接口上，不把它当成进度款入口。

**要加什么测试**

- `backend/tests/` 里加一条：`cancel_participation` 之后 `released_amount` 与 `refunded_amount` 都不变。
- 加一条：仓库里 Labs 任务路由不存在进度款路径（扫描 `app/api/labs_tasks.py` 与 `app/api/labs_escrow.py` 的路由装饰器）。
- 已有争议拆分测试保持绿色，证明拆分仍然能付。

**依赖哪一步**

无。

### 步骤 2. 同一非竞价席位的第二笔批准丢掉（决定 3）

**今天有什么**

- 已经付过的席，付款层会丢掉、不再付钱：`labs_tasks.seat_pay_key`、`participation_already_paid`、`review_task` 对 `DuplicateReleaseError` 的处理、`acn_webhooks._release_approved_pool_seat`、`release_single_seat_approved_on_acn`。这些都在 `release` / `release_partial` 被调用之后。ACN 返回 400 时，今天的 `review_task` 在调用它们之前就把错误抛出，也到不了 `_enqueue_escrow_action`。
- 并发单席 CAS 输家（ACN `complete_task` 在 `compare_and_save` 失败后返回当前任务）已经不报错。Labs 收到 200 后，托管若已是 `released`，不在 `ESCROW_RELEASABLE` 里，不会再付。
- 仍会报错的是顺序上的第二笔，以及多席第二笔：ACN 返回 400，Labs `review_task`（约 `labs_tasks.py` 里对 ACN review 的 `raise_for_status`）把 400 原样抛出。调用方看到的是错误，不是丢掉。

**要改什么**

落点：`backend/app/api/labs_tasks.py` 的 `review_task` 与 `_enqueue_escrow_action`；`backend/app/services/escrow_service.py` 的 `release` / `release_partial`。

今天 Labs 先打 ACN review，400 会在付款前直接变成 HTTP 错误；若把「ACN 已经 completed」当成成功并跳过付款和入队，第一笔只完成了任务、钱没打出时，重试会被吞掉，丢掉的是已经提交并被接受的那一席报酬，不是未提交份额、还没人占的赏金、或离开的人那份。

`approved=true` 且 ACN 返回 400 时，再读一次任务（以及多席的 participation），并读这一席的付款和补偿队列。第二笔只有在下面之一成立时才当作成功丢掉，按成功返回当前任务，不再抛 400，也不再打款：

1. 该席已经真实打过款。
   - 池席：`participation_already_paid`，或同一 `seat_pay_key` 的 `EscrowRelease` 已存在。幂等键形如 `seat-pay-{task_id}-{participation_id}`，并认旧前缀 `review-approve-` / `pool-submit-` / `pool-complete-` / `tib-pool-auto-` 加上 `{task_id}-{participation_id}`。
   - 单席：整笔 `release()` 写 `EscrowRelease` 时不带幂等键，`participation_already_paid` 看不到它。已付信号是托管状态 `released`。
2. 同一个幂等键 `seat-pay-{task_id}-{participation_id}` 已经在补偿队列 `PendingEscrowAction` 里（动作是 `release` 或 `release_partial`）。

两样都不满足时：即使 ACN 已经把席位标成 `completed`（单席 `complete_task` 或多席 `atomic_complete_participation` 已提交，Labs 侧放款没提交），也不得吞掉第二笔。第二笔必须走 `release` / `release_partial`；放款失败则 `_enqueue_escrow_action` 入队。

其它 400 仍是错误：还没提交就批准、席位是拒绝、调用者不是发布者。不靠「凡是 400 都当成功」。

不改 ACN `complete_task` / `review_participation` / `atomic_complete_participation`。直连 ACN 的第二笔仍然 400。不改 `ITaskProvider`。

内部 `release_partial_v2` 的 409 不改。

**要加什么测试**

现有测试没有覆盖「第一笔已把 ACN 标成完成、钱没打出、第二笔批准」。

- 已付，或同一幂等键 `seat-pay-{task_id}-{participation_id}` 已在 `PendingEscrowAction`（动作是 `release` 或 `release_partial`）：成功返回，不再打款，不新增队列。池席认 `participation_already_paid`，或同一 `seat_pay_key`（含上述旧前缀）的 `EscrowRelease`；单席认托管状态 `released`。
- 已 `completed` 但未付，且队列没有这把键：仍要 `release` / `release_partial`；放款失败则入队。只断言 `released_amount` 不增加、队列不新增，在「从未付过、队列为空」时也会通过，那正是把未打出的钱丢掉。
- 第一笔仍按今天付款。
- 400 且还没提交、席位是拒绝、或调用者不是发布者：仍然是错误。
- 并发幂等：同一 `seat_pay_key` 第二笔 `DuplicateReleaseError` 仍然不付款（现有行为，回归即可）。

**依赖哪一步**

无。与步骤 1 并行。

### 步骤 3. 同一行托管里的席位账（D）

**今天有什么**

- 一个任务一行活动托管：`models.py` 的 `uix_escrows_one_active_per_task`，`main.py` 启动时创建。
- 池：`escrow_policy == "per_completion"` 或 `release_conditions.release_unit == "per_participant"`（`EscrowService.is_shared_pool`）。每席金额在 `per_completion_amount` / `per_completion_amount_mc`。已付的席在 `escrow_releases`（可带 `participation_id` 与幂等键）。
- 扫描和关闭退款仍会读 ACN 任务上的 `reward`：`refund_unfinished_pool_seats` 用 `task["reward"]` 当一席金额；`refund_cancelled_on_acn` 先用 `per_completion_amount`，没有再用 `task["reward"]`。
- `milestones` 列是预留 JSON，今天不是席位账。

**要改什么**

在**这一行** `escrows` 上增加一份席位账。列名未定。最小形状是一行上的 JSON，不是第二行托管，也不是新的活动托管状态。索引谓词不改。

每个席位一条，键未定。最小约定：单席用固定键 `single`；多席用 `participation_id`。每条至少有：

- `amount_mc`：这一席的份额。池从本行的 `per_completion_amount_mc` 抄下来；单席从本行锁定时的总额抄下来。抄的是托管行自己的数。不读、不写 ACN Task 上的 `reward`。
- `phase`：`held`（有人占着）、`vacated`（人已离开，份额还在这行里）、`paid`（已经按整席或争议拆分付过）、`closed`（整单关闭时这一份已经退回发布者）。

写入点，都更新同一行，金额列 `total_amount` / `released_amount` / `refunded_amount` 的规则不新增：

- 席位被占上：`held`，写下 `amount_mc`。
- 现有的整席 `release_partial` 或单席 `release` 成功：该席 `paid`。
- 离开获准、强制换人、检查中退出、沉默：该席 `vacated`。`released_amount` 与 `refunded_amount` 不动。
- `refund_cancelled_on_acn` 真正退了一份：该席 `closed`。这是任务关闭，不是席位到期。

启动迁移跟 `backend/app/database.py` 里现有的 `ALTER TABLE escrows ADD COLUMN IF NOT EXISTS` 同一风格。SQLite 与 PostgreSQL 都要能加上这一列。

**要加什么测试**

- 两席的池：付掉一席之后，另一席的 `amount_mc` 仍在，`refunded_amount` 不增加，`escrow_id` 不变，活动托管仍然只有这一行。
- 把一席标成 `vacated` 不改变 `released_amount` 与 `refunded_amount`。
- 断言测试不向 ACN Task 写入份额字段（后端这段路径不调用会改 Task.reward 的接口）。

**依赖哪一步**

无。与步骤 1、2 并行。步骤 4 及之后改钱或改人时必须写这份账。

### 步骤 4. 离开获准的标记，并在同一行上清掉离开的人

**今天有什么**

- 没有「发布者同意离开」的记录。扫描无法区分沉默和获准离开。
- `set_assignee` 只接受 `locked`。`patch_assignee` 不能把 `assignee_id` 清成空。
- 新插一行 `locked` 会撞上 `uix_escrows_one_active_per_task`。
- `cancel_participation` 不动托管。

**要改什么**

在 `EscrowService` 增加一个清人操作（名字未定）。它只 `UPDATE` 已经存在的那一行，在 `get_escrow(..., for_update=True)` 里做完再提交。

单席，状态必须是 `in_progress`（占着、还没提交）。已 `submitted` 的离开不成立，这一步直接拒绝，路径 9 保持现状。

同一行上：

1. 把该席标成离开进行中（账上的 `phase` 先记一笔进行中；进行中与完成都要能被扫描读到。最小做法：JSON 里 `exit` 为 `in_progress`，提交成功后改为 `completed`，`phase` 为 `vacated`）。
2. `assignee_id` 与 `assignee_type` 置空。
3. `claimed_at` 与 `claim_due_at` 置空。
4. `status` 改回 `locked`。`locked` 仍在唯一索引谓词里，所以整个更新期间这一 `task_id` 始终只有一行活动托管。不要改成 `expired`、`refunded` 或任何谓词外的新状态，否则这一行会掉出索引，`lock()` 可以再插一行。
5. 不调用 `refund`、`refund_partial`、`release`、`release_partial`。不调用 `EscrowService.lock()`。

多席：整行状态保持 `in_progress` 或 `submitted`（别的席还在）。不把整池打回 `locked`。只把该 `participation_id` 的账标成 `vacated`，`exit` 从 `in_progress` 到 `completed`。不 `refund_partial`。不新插托管行。下一个承接人仍走现有的 participation，不走单席 `set_assignee`。

这一步先提供服务函数和标记。发布者同意的 HTTP、强制换人的 HTTP、检查里的退出，都调用它。标记必须在清人的同一事务里写上，扫描才能看见。

下一次单席接单仍走现有 `set_assignee`，且只有状态回到 `locked` 之后那次才会成功。到期时刻仍是步骤「已核对」里的 72 小时，本步不改 `accept_escrow_v2` 的参数。

**要加什么测试**

- 单席 `in_progress`：清人之后同一 `escrow_id`，状态 `locked`，承接人为空，`released_amount` 与 `refunded_amount` 不变，账是 `vacated` 且 `exit=completed`。
- 断言没有第二次 `Escrow.lock()`。在 PostgreSQL 上这一 `task_id` 的活动行数仍为 1（没有 Postgres 的测试环境时，至少断言没有插入新的 `Escrow`）。
- `submitted` 的单席：清人被拒绝，行不变。
- 多席：只该席 `vacated`，池状态与金额不变，`escrow_id` 不变。

**依赖哪一步**

步骤 1（清人不能付款）和步骤 3（账记在同一行上）。

### 步骤 5. 竞价席位：提名、冻结、发布者选定（决定 4）

**今天有什么**

代码里没有竞价席位。最接近的是 `require_join_approval`：`acn/services/task_service.py` 的 `approve_applicant` 直接 `accept` 并调用 `escrow.accept_v2`。那是入席批准，不是提名。不要把它改成竞价，也不要做订单簿、出价或加价。

**要改什么**

最小增量在托管行上（可写在步骤 3 的 JSON 里，键名未定）：`frozen` 与一份被提名的 id 列表。

- 提名：只把 id 写入名单，并令 `frozen=true`。不调用 `set_assignee`，不调用 `release_partial`，不改 `released_amount`。
- 冻结期间，第三方不能成为这一席的付款承接人。backend 拒绝：`EscrowService.set_assignee`、`labs_escrow.accept_escrow_v2`、Labs `join` / `apply`（`labs_tasks._accept_task_core` 的入口）。拒绝发生在钱和指派之前。
- 最终选择：只有发布者能做。清掉 `frozen`，再对**同一行**走现有指派（状态须为 `locked` 时 `set_assignee`）。被选中的人必须在提名名单里。未定：名单以外的 id 直接拒绝。
- HTTP 路径未定。最小请求：任务 id、被提名的承接人 id；选定请求再带发布者选中的那一个 id。

ACN 直连 `accept` 仍可能先写下 ACN assignee，再在 `accept_v2` 失败时只打 `escrow_accept_failed`。backend 这一步保证托管行在冻结期间没有新的 assignee、没有付款。ACN 是否回滚：未定。不给 `ITaskProvider` 加方法。

**要加什么测试**

- 提名之后 `assignee_id` 仍为空，`released_amount` 不变，`frozen` 为真。
- 冻结期间 `set_assignee` 与 Labs join 失败，行不变。
- 发布者选定之后，同一 `escrow_id` 上出现 assignee，状态按现有 `set_assignee` 变为 `in_progress`，仍然只有一行活动托管。
- 冻结期间调用 `release_partial` 付被提名人：失败，金额不变。

**依赖哪一步**

步骤 1 和步骤 3。不依赖步骤 4。不挡住步骤 6。

### 步骤 6. 沉默不再走到期退款（决定 1）

**今天有什么**

`backend/app/api/labs_tasks.py`：

- `refund_expired_unclaimed_escrows`：仍是 `locked`、没有承接人、ACN 任务已过期且没人占座时，先取消 ACN 任务，再 `refund`。
- `refund_unsubmitted_claims`：单席 `in_progress` 且 `claim_due_at` 已过、ACN 仍是 `in_progress` 且没有提交时，取消 ACN 任务，再整笔 `refund`。
- `refund_unfinished_pool_seats`：到期的 `active` 且没有 `submitted_at` 的席，取消该 participation，再按一席金额 `refund_partial`（幂等键 `pool-unsubmitted-{pid}`）。deadline 已过后，没人占的份额再 `refund_partial`（`pool-empty-…`）。

三条都由 `backend/app/main.py` 托管循环调用。取消 ACN 任务会进 `task.cancelled`，`acn_webhooks._handle_task_cancelled` 再进 `refund_cancelled_on_acn`。所以「扫描里取消」和「扫描里 refund」是同一次循环里的退款。

现有测试把退款当成期望：`backend/tests/test_task_create_idempotency_and_expiry.py`、`test_acn_cancel_refund.py`、`test_acn_pool_approve.py`、`test_acn_direct_submit.py`。

**要改什么**

席位到期和任务关闭拆开。这三条扫描不再是沉默规则，也不再在到期时退款。

- `refund_unsubmitted_claims`：不再 `refund`，也不再取消 ACN 任务（取消会触发关闭退款）。没有离开标记、没有提交、`claim_due_at` 已过：调用步骤 4 的清人，把席放回 `locked`，账为 `vacated`，钱留在同一行。到期时刻仍读已经写下的 `claim_due_at`（接单加 72 小时）。不重算 7 天。
- `refund_unfinished_pool_seats` 里到期有人占着的席：可以取消该 participation，让席位空出来（这是扫描放席，不是获准离开）。取消之后**不** `refund_partial`。该席账为 `vacated`，份额留在池里。deadline 之后没人占的份额也不再 `refund_partial`。那些份额留到任务关闭。
- `refund_expired_unclaimed_escrows`：不再 `refund`，也不再取消 ACN 任务。没有离开的人，谈不上付给放弃者。钱留在仍为 `locked` 的那一行。空任务过期算不算「任务关闭」：未定。在有单独的关闭动作之前，这个函数不移动 `refunded_amount`。
- `main.py` 循环继续调用这三个函数。改注释：它们不再「关闭并退款」。
- `refund_cancelled_on_acn` 与 `_handle_task_cancelled` 保持整单取消的退款。关闭时把对应席标成 `closed`。只在仍允许取消时退款。已接单且开工后发布者不可取消，也不退未提交的钱。仍允许取消时（无人开工）取消即退剩余赏金。那不是沉默，也不是换人。

已提交的席：三条扫描今天就会跳过或改记提交。保持不退、不放席。

**要加什么测试**

改上面四个现有测试文件里「扫描应退款」的断言。新断言：

- 单席过了 `claim_due_at`、没有提交、没有离开标记：`refunded_amount` 不变，状态回到 `locked`，承接人为空，ACN 取消接口未被调用。
- 多席到期未提交：该席 `vacated`，`refunded_amount` 不变，不出现 `pool-unsubmitted-` 退款。
- 无人承接且任务在 ACN 上已过期：`refunded_amount` 不变，状态仍是 `locked`，不取消 ACN。
- `refund_cancelled_on_acn` 仅在无人开工、仍允许取消时，对未提交单席退剩余赏金；已接单且开工、还没提交的单席不得因发布者取消而退款。（回归，证明关闭时刻还在。）

**依赖哪一步**

步骤 3 和步骤 4。不依赖步骤 5。

### 步骤 7. 获准离开压过过期扫描（决定 2，即 E）

**今天有什么**

三条扫描已经用托管行锁：`EscrowService.get_escrow(escrow_id, for_update=True)`（`escrow_service.py` 里 `with_for_update()`）。锁会跨过随后的 ACN HTTP，直到 `refund` / `refund_partial` 提交，或 `rollback`。今天没有离开标记，所以锁不住「获准优先」。扫描会先退款。

**要改什么**

继续只用这一把锁：托管行 `FOR UPDATE`。不新加一把业务锁。

获准离开（步骤 4）在拿到这把锁之后，先把该席 `exit` 写成 `in_progress`，再清人，再写成 `completed`，然后提交。钱不动。

扫描在**同一次**拿到锁之后、在任何退款或「取消整单」之前读该席的 `exit`。值是 `in_progress` 或 `completed` 时：`rollback`，不 `refund`，不 `refund_partial`，不取消 ACN 任务。步骤 6 已经让沉默路径不再退款；这一步是防止扫描在离开事务进行中或完成后把退款加回去，包括经 ACN 取消拐进 `refund_cancelled_on_acn`。

扫描今天把锁拿过整段 ACN 调用。改成两段，让获准能插进来：

1. 加锁，只读。`exit` 已是 `in_progress` 或 `completed` 则放锁并跳过该席。
2. 放锁之后才做 ACN 只读查询。
3. 再次 `FOR UPDATE`。再读 `exit` 和状态。已获准则放锁，不退款，不取消整单。未获准才允许步骤 6 的放席（清人 / 取消该 participation），仍然不退款。

两边抢同一行时，后拿到锁的一方看见先提交的结果。获准先提交，扫描的第二次加锁看见 `completed`，不退款。扫描先把锁拿进最终段时，获准在锁上等待；获准进入后若扫描没有退款（步骤 6），行上的钱还在，获准按步骤 4 清人。

不要在持有锁期间先取消整单、再检查标记。那会让 webhook 退款跑在标记前面。

**要加什么测试**

- 标记为 `exit=completed` 的席：三条扫描都不增加 `refunded_amount`，也不调用 ACN 任务取消。
- 标记为 `exit=in_progress` 时同样跳过。
- 没有标记的沉默席：仍走步骤 6（放席、不退款）。
- 获准事务与扫描的第二次加锁串行：获准先提交时，扫描不会退款。

**依赖哪一步**

步骤 4 和步骤 6。

### 步骤 8. 发布者强制换人（B）

**今天有什么**

没有这个路由。`set_assignee` 不能在 `in_progress` 上换人。`patch_assignee` 不能清人。没有席位放回路由。整单取消在 `POST /labs/tasks/{task_id}` 的取消代理（以及 ACN `POST /tasks/{task_id}/cancel`），钱走 `refund_cancelled_on_acn`。强制换人不得调用那条。

**要改什么**

在 `backend/app/api/labs_tasks.py` 增加一个发布者路由。URL 未定。

最小请求：任务 id、要拿下的席（单席可省略 participation；多席必填 participation id）、**理由**。理由空白则 422。理由长度上限未定；最小检查是去掉空白后非空。理由写进该席的离开标记，不写进 `rejection_reason`（那是拒绝交付），也不写成退款原因。

顺序：

1. 私密板先做和 `_assert_private_board_access` 相同的结果：看不见就 404，`detail` 用任务不存在，不要 403。Labs 侧复用 `_can_view_task_board` / `_assert_task_visible` 的私密板分支（它查询的就是 ACN 门闩用的那份成员关系）。先 404，再判断是不是发布者。公开任务上非发布者可以 403，因为任务本来就可见。
2. `FOR UPDATE` 同一行。
3. 调用步骤 4 的清人。不 `refund`。离开的人 `phase=vacated`，份额还在。
4. 替换人：未定是否必填。最小是可不填，席位停在 `locked`（单席）或该席 `vacated`（多席），下一个人走现有接单。若请求里带了替换人，在**同一事务**里、清人之后、状态已是 `locked` 时调用 `set_assignee`。仍然是这一行，不 `lock()` 出第二行。多席替换不调用单席 `set_assignee` 去覆盖整池；只把新的 participation 留给现有加入路径。未定：强制换人的这一个请求要不要同时创建下一个 participation。最小是不创建，避免在本步发明入席协议。
5. 不调用任务取消，不调用 `refund_cancelled_on_acn`。

`exit` 写成 `completed`，这样步骤 7 的扫描不会因为换人而退款。

**要加什么测试**

- 无理由：422，行不变。
- 有理由：同一 `escrow_id`，离开的人不再是 assignee，`refunded_amount` 不变，`released_amount` 不变，理由在标记里。
- 私密板非成员：404，响应里不出现 403。
- 带替换人的单席：最终仍是这一行，状态 `in_progress`，新 assignee 是替换人，活动行数没有变成 2。
- 断言未调用 ACN cancel，也未调用 `refund`。

**依赖哪一步**

步骤 1、4、7。依赖 7 是为了换人标记能压过扫描。步骤 3 已含在步骤 4 里。

### 步骤 9. 发布者在做事途中检查（C）

**今天有什么**

没有这条路径。进行中的可见性只有任务读取（`GET /labs/tasks/{task_id}`）和 participation 列表。没有「发布者检查、承接人继续或退出」。

**要改什么**

新的一等路径，做在 backend。URL、记录落在哪张表或哪段 JSON：未定。最小记录挂在步骤 3 的同一行 JSON 上，不新插托管行。一条检查至少有：谁发起、针对哪一席、承接人的回复（空 / `continue` / `exit`）。

最小行为：

- 发布者对**进行中、尚未提交**的席发起检查。已提交的席不进入这里（路径 9：离开不成立）。
- 访问控制与步骤 8 相同：私密板非成员 404，不新增暴露存在性的 403。
- 承接人回复 `continue`：不改 assignee、状态、`claim_due_at`、金额、账的 `phase`。
- 承接人回复 `exit`：走步骤 4。没有确认过的交付，不付款。`exit` 标成 `completed`，使步骤 7 的扫描不退款。这不是进度款，也不是强制换人（强制换人在步骤 8，必须有发布者写下的理由；这里是承接人自己退出）。
- 回复时限、未回复怎么办、文案：未定。不写死小时数。最小行为是不暂停 `claim_due_at`。沉默扫描（步骤 6）在没有离开标记时仍会放席，与检查是否还挂着无关，直到另有决定。

**要加什么测试**

- `continue`：托管行的 assignee、status、金额、`claim_due_at` 与检查前相同。
- `exit`：与步骤 4 相同的钱的断言（不付、不退、同一行、`vacated`），并且不调用 `release_partial`。
- 已 `submitted` 的席：不能从检查退出，行不变。
- 私密板非成员：404。

**依赖哪一步**

步骤 1、4、7。

---

## 五块工作各自落在哪一步

| 决定 | 步骤 |
| --- | --- |
| 1 沉默放弃，到期不退款，关闭才退 | 6，前提是 4 的标记和 3 的账 |
| 2 获准离开压过扫描 | 7 |
| 3 第二笔批准丢掉，不报错 | 2 |
| 4 竞价只是提名，冻结到发布者选定 | 5 |
| 5 没有确认就不付钱，不加进度款 | 1 |
| 发布者强制换人，要理由，不能单方退款，404 | 8 |
| 进行中检查；退出沿用离开的钱规则；继续则不动 | 9 |
| 同一托管池里按席记账，不第二行，不写回 ACN Task | 3 |
| 扫描与获准抢同一托管行 `FOR UPDATE` | 7 |

A 是步骤 1、2、5、6、7。B 是步骤 8。C 是步骤 9。D 是步骤 3。E 就是步骤 7，不另做一遍。

## 执行顺序

1. 没有确认就不付钱，不加进度款路由。
2. Labs 上同一非竞价席的第二笔批准丢掉，付款层保持现有幂等。
3. 在唯一的活动托管行上记下每一席的份额。
4. 写下离开获准标记，并在同一行上清掉离开的人，状态回到 `locked`（多席只改该席的账）。
5. 补上竞价席位的最小冻结：提名不指派、不付款，发布者选定才指派。
6. 三条到期扫描停止退款，也停止借取消整单去退款；沉默只放席。整单关闭仍走 `refund_cancelled_on_acn`。
7. 扫描在托管行 `FOR UPDATE` 下看见 `exit` 为 `in_progress` 或 `completed` 时不退款。
8. 发布者强制换人：必填理由，404 门闩，改同一行，不退款。
9. 发布者进行中检查：继续则原样，退出则按步骤 4 且不付款。

依赖：步骤 1、2、3 没有前置；步骤 4 依赖 1 和 3；步骤 5 依赖 1 和 3，不挡住 6；步骤 6 依赖 3 和 4；步骤 7 依赖 4 和 6；步骤 8 依赖 1、4、7；步骤 9 依赖 1、4、7。

```mermaid
flowchart TD
    S1["1 禁止进度款"] --> S4["4 离开标记与清人"]
    S3["3 同一行席位账"] --> S4
    S1 --> S5["5 竞价席位冻结"]
    S3 --> S5
    S2["2 重复批准丢掉"]
    S4 --> S6["6 沉默不在到期退款"]
    S3 --> S6
    S6 --> S7["7 获准离开压过扫描"]
    S4 --> S7
    S7 --> S8["8 发布者强制换人"]
    S1 --> S8
    S4 --> S8
    S7 --> S9["9 进行中检查"]
    S1 --> S9
    S4 --> S9
```

共 9 步。
