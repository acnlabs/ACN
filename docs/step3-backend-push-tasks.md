# 五步计划第三步：backend 经 HTTP 把任务推进 ACN

适配器留在 backend。这一步只把五个写动作的 HTTP 推送收口到现有客户端。不改放款。

## 这一步做什么、不做什么

做：

- 创建、接单、提交、批准、取消，继续由 Labs 经 HTTP 推进 ACN 上已有的任务路由。
- 推送函数补在 `backend/app/clients/acn.py`。路由仍负责鉴权头、托管和错误映射。

不做：

- 不改放款数学，不重写 `release` / `release_partial`，不改 `_recover_completed_seat_approval`。
- 不把适配器搬进 ACN，不在 ACN 里加载 Labs。
- 不改用 `app/services/acn_client.py` 的 SDK `ACNClient`（那是第二套；单例不带内部令牌，注释写明只服务公开读）。
- 不提交。

## 五个动作的现有调用链

Labs 路由前缀是 `/api/labs/tasks`（`labs_tasks.py` 的 `router` 挂在 `/api` 下）。五个动作今天都用 `_acn_client()`（即 `app/clients/acn.py` 的 `acn_client`）直接 `httpx` post。该模块没有对应的任务方法。

| 动作 | backend 函数 | 客户端方法 | ACN 路径 | 现在缺什么 |
| --- | --- | --- | --- | --- |
| 创建 | `create_task` → `_create_task_impl` | 无。内联 `client.post` | 公开板：`POST /api/v1/tasks`。私人看板：`POST /api/v1/tasks/internal/boards/{board_id}/tasks` | `app/clients/acn.py` 上没有这两个 post |
| 接单 | `join_task` / `apply_for_task` / 已废弃的 `accept_task` → `_accept_task_core` | 无 | `POST /api/v1/tasks/{task_id}/accept`。ACN `tasks.py` 没有单独的 `/join` | 没有 `accept_task` 方法 |
| 提交 | `submit_task` → `_submit_task_core` | 无。提交前会 GET `/api/v1/tasks/{task_id}`；studio 再试 GET `/internal` | `POST /api/v1/tasks/{task_id}/submit` | 没有 `submit_task` 方法 |
| 批准 | `review_task`（`approved=true`） | 无 | `POST /api/v1/tasks/{task_id}/review` | 没有 `review_task` 方法。400 必须原样交回路由 |
| 取消 | `cancel_task` | 无。创建失败时的补偿也打同一路径 | `POST /api/v1/tasks/{task_id}/cancel` | 没有 `cancel_task` 方法 |

申请通过是另一条：`approve_applicant` 打 `POST /api/v1/tasks/{task_id}/participations/{participation_id}/approve`。不是这五个动作里的批准。

## backend 怎么调 ACN 的 `/api/v1/tasks`

客户端模块：`backend/app/clients/acn.py`。

- 基址：`ACN_API_BASE = {settings.acn_url}/api/v1`。
- HTTP 客户端：`acn_client()`。`labs_tasks.py` 里叫 `_make_acn_client` / `_acn_client`。
- 鉴权头：`acn_internal_headers()`（`labs_tasks` 里叫 `_acn_auth_headers`）加上 `_get_auth_headers`。
  - `X-Internal-Token`：`settings.acn_internal_token`，否则 `settings.internal_api_token`。两个都空则不带头。
  - 同时带 `X-Creator-Type`、`X-Creator-Id`、`X-Creator-Name`。
  - 人类且配置了 `AGENTPLANET_SERVICE_AGENT_ID`、又没传 `as_principal=True` 时，创建者头改成平台服务代理。
  - `as_principal=True` 的情况：私人看板的创建；人类的接单和提交；私人看板任务的批准和取消。
- ACN 写路由用 `require_task_write_auth`：内部令牌对上则视为 internal，再用 `X-Creator-*` 解析操作者（`_resolve_actor`）。私人看板创建走 `InternalTokenDep`，不是这条。
- 错误：`httpx.HTTPStatusError` 变成同状态码的 `HTTPException`，正文是 `Failed to …: {上游 body}`。`httpx.RequestError` 变成 503，码 `ACN_UNAVAILABLE`。批准的 400 不走这条，见下一节。

`app/services/` 里没有五个动作使用的任务写客户端。`app/services/acn_client.py` 只再导出 SDK，Labs 这五条不调用它。

## 适配器放哪

放在 `backend/app/clients/acn.py`。不要新文件，不要改走 SDK。

要补的函数名（只加名字，这一步的计划不写补丁）：

- `post_task`：`POST /api/v1/tasks`
- `post_private_board_task`：`POST /api/v1/tasks/internal/boards/{board_id}/tasks`
- `accept_task`：`POST /api/v1/tasks/{task_id}/accept`
- `submit_task`：`POST /api/v1/tasks/{task_id}/submit`
- `review_task`：`POST /api/v1/tasks/{task_id}/review`。必须把状态码和正文交回调用方，400 不能在客户端里当成成功。
- `cancel_task`：`POST /api/v1/tasks/{task_id}/cancel`

调用方仍是现在的五个处理函数。托管、通知、创建回滚留在 `labs_tasks.py`。

## 和九步计划第二步放款判定的衔接

批准仍由 backend 的 `review_task` 先做发布者与入参判定，再调 ACN `POST /api/v1/tasks/{task_id}/review`。ACN 返回 400 且 `approved=true` 时，现有 `_recover_completed_seat_approval` 决定跳不跳过：已付钱，或同一 `seat-pay-{task_id}-{participation_id}` 已在待补偿队列（`PendingEscrowAction`，动作 `release` / `release_partial`，状态 `pending`），才跳过，不再打款、不新增队列。否则放款（`release` / `release_partial`），放款失败再 `_enqueue_escrow_action` 入队。其它 400 仍是错误。

代码里的已付信号：池席是 `participation_already_paid`（认 `seat-pay-` 以及旧前缀 `review-approve-` / `pool-submit-` / `pool-complete-` / `tib-pool-auto-`）。单席是托管状态 `released`；`_recover_completed_seat_approval` 里单席的 `queued` 固定为 False，因为单席 `release()` 不写幂等键。第三步不改这个判定，只保证 review 的状态推送，400 原样交回 `review_task`。

## 这次读到的约束

- `use_escrow`：`_create_task_impl` 发给 ACN 的 body 固定 `"use_escrow": False`。注释写明托管由 backend 自己锁，避免 ACN 再回调锁一笔。Labs 响应里的 `use_escrow` 是 `total_budget > 0`，不转发给 ACN。私人看板创建在 ACN 侧若 `use_escrow` 为真，和非法 `board_id` / 子网 / 群组一起被拒（400）。
- 不要复制子网 harness：ACN `TaskService.create_task` 在落库前从 metadata 去掉 `harness_url`、`harness_secret`、`dispatch_address`、`dispatch_key`。公开响应再去掉 `harness_secret`。Labs 创建响应也会去掉 `harness_secret` 和 `platform_secret`。
- 私人看板 404：`subnet_slug` 以 `board:` 开头时，`_assert_private_board_access` 查不到权限就抛 `TASK_NOT_FOUND` 404。接单、提交、批准、取消都会走。创建私人任务走内部板路径，权限失败同样 404。
- 席位释放：当前工作区已有 `POST /api/v1/tasks/{task_id}/seats/free`（`free_seat`，要 `X-Internal-Token`）。backend 里没有 `seats/free` 调用，Labs 尚未调用。这一步不接上。

## 建议的实施顺序

1. 在 `app/clients/acn.py` 加上面六个函数。入参沿用路由已经组好的头和 body。返回状态码和正文，不吞 400，不放款。
2. `create_task` / `_accept_task_core` / `_submit_task_core` / `review_task` / `cancel_task` 改为调用这六个函数。ACN 路径保持上表，不改。
3. `review_task` 收到 400 后仍进 `_recover_completed_seat_approval`。已付或同一 seat-pay 键已在待补偿队列则跳过；否则放款或入队。这一段原样留下。
4. 创建 body 继续传 `use_escrow: false`。不把 harness 字段写进任务。不从 Labs 调用 `seats/free`。
5. 核对五个 Labs 路由仍打到上表的 ACN 路径；重复批准的跳过与补放款行为与改前一致。
