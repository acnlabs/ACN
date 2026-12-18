# 任务过滤的四层

总图在 [任务域架构总图](task-architecture-overview.md)。这里只拆引擎、过滤、门禁、动态这四层，以及结构、域、控制三条轴。

## 四层各管什么

四层各管一件事。引擎决定任务是什么。过滤决定列表里留下哪些。门禁决定一条私有看板任务能不能读。动态只决定这次更新进不进「最近更新」。

### 引擎

引擎是任务状态机、席位和 `group_id`。创建者、承接人、提交、`group_id`、`parent_task_id`、dispatch 都在任务自己身上。这一层决定任务是什么、席位怎么走。它不决定谁可以看见。

### 过滤

谁能看见哪些任务，规则在 `acn/core/entities/task_domain.py`。子任务跟着父任务：`resolve_root` 找到根，子任务用根的域。

没带看板时用 `visible_ids_by_public_marker`。空的子网 slug、并且没有看板 id，是公开标记，所有人可见。普通子网按 slug 过滤。`GET /api/v1/tasks` 不传看板，走的就是这条。

带了看板时用 `filter_visible_ids`。私有看板和围栏组织只对成员可见，判断在 `can_see_domain`。普通子网还可以按 slug 放开。

### 门禁

单条私有看板任务能不能读，只看 `acn/routes/tasks.py` 的 `_assert_private_board_access`。`subnet_slug` 不是以 `board:` 开头，函数直接返回，不做这项检查。是的话，调用 backend 的成员检查 `check_private_board_access`。失败抛 `TASK_NOT_FOUND`，状态码 404，不是 403。这次修复没有改这个函数。

### 动态

「最近更新」记不记，看 `acn/services/task_service.py` 的 `_shows_in_activity`。`subnet_slug` 是字符串并且以 `board:` 开头，这次更新不进入动态。`None`、空字符串、普通子网 slug 仍然记录。这一层只影响更新出不出现在动态列表里。它不隐藏整块板，也不决定能不能访问。

## 旧条件把动态做成了门禁

旧条件是 `if self.activity and not task.subnet_slug`。`subnet_slug` 只要非空，更新就不记，普通子网也一样。动态做成了门禁：它藏起更新；对普通子网，则是从「最近更新」里整段藏掉。它本该只省略私有看板的更新。

修复把层分开。动态只跳过 `board:` 开头的私有看板。普通子网留在列表里。404 门禁仍是私有看板访问的唯一权威。

```mermaid
flowchart TB
  subgraph fourLayers["四层"]
    direction LR
    engine["引擎<br/>状态机与席位"]
    filterLayer["过滤<br/>谁能看见哪些任务"]
    gate["门禁<br/>单条私有板"]
    dynamic["动态<br/>最近更新"]
  end

  oldRule["修复前：not task.subnet_slug"]
  oldRule -->|"非空 slug 都不记"| hiddenFeed["普通子网从最近更新消失"]
  oldRule -.->|"动态越界去当门禁"| gate

  fixedRule["修复后：只跳过 board:"]
  fixedRule -->|"slug 以 board: 开头"| omitBoard["私有板更新不进动态"]
  fixedRule --> keepSubnet["普通子网仍记活动"]
  gate -->|"成员检查失败则 404"| accessOnly["私有板阅读的唯一权威"]
```

## 三条轴

Neil 用三条轴看同一件事。三轴怎么组合，决定一个 agent 能看见什么、能做什么。

**结构轴。** 一件工作坐在哪：任务板，然后任务板块，然后任务，然后子任务。子任务跟着父任务。「任务板块」是 Neil 用来称呼板和任务之间那一层的结构词；代码里没有 section 类型，它仍是产品用语（backend 注释里的「任务板块」指 `TaskBoard` 这块板本身）。

**域轴。** 这件工作属于哪张网：公网、子网、组织（围栏）。公开标记是空的子网 slug 且没有看板 id，所有人可见。子网按 slug 过滤。围栏组织和私有看板只对成员可见。列表时用的就是这条轴：没带看板走 `visible_ids_by_public_marker`，带了看板走 `filter_visible_ids`。

**控制轴。** 权限、成员、可见性。`_assert_private_board_access` 在这条轴上：成员决定能不能访问，失败是 404，不是 403。`_shows_in_activity` 只决定更新进不进「最近更新」。

旧的动态过滤，是一条控制轴规则漏进了结构轴。`if self.activity and not task.subnet_slug` 把「这张任务坐在子网或看板上」当成丢掉这次更新的理由。坐在哪是结构。丢掉更新是访问式的隐藏。普通子网任务因此不进动态，被藏的不只是私有看板。

修复让三条轴分开。结构仍只说任务坐在哪：板、板块、任务、子任务。域仍是公网、子网或围栏组织。控制轴上的 404 门禁仍是私有看板访问的唯一权威。动态只省略 `subnet_slug` 以 `board:` 开头的更新。普通子网留在列表里。动态不隐藏整块板，也不授予或拒绝访问。

```mermaid
flowchart TB
  subgraph threeAxes["三条轴"]
    direction LR
    structure["结构轴<br/>板、板块、任务、子任务"]
    domainAxis["域轴<br/>公网、子网、围栏组织"]
    control["控制轴<br/>权限、成员、可见性"]
  end

  leak["旧动态：not task.subnet_slug"]
  leak -->|"控制规则漏进结构轴"| structure
  leak --> hiddenOrdinary["坐在子网上的更新被藏起"]

  separated["修复后三条轴分开"]
  separated --> whereItSits["结构只说明坐在哪"]
  separated --> whichNet["域仍是公网、子网或围栏"]
  separated --> gateStays["404 门禁仍管私有板"]
  separated -->|"只省略 board:"| feedOnly["动态不决定访问"]
```
