# 任务域架构总图

一张图看当前任务域的层级。细节在 [任务层级设计](task-hierarchy-design.md)，看板在 [看板在架构中的位置](task-board-layers.md)，交接顺序在 [任务层级交接](task-hierarchy-migration-handover.md)。

2026-12-17：当前路径是轻量 `ITaskProvider`。调用只向下：上层调中间，中间调底层。引擎不认识上面两层。全量搬迁是以后的选项，图里用虚线。

```mermaid
flowchart TB
  subgraph biz["上层 · backend 业务"]
    direction TB
    ui["看板 UI"]
    sub["子任务"]
    activity["域过滤动态"]
  end

  subgraph mid["中间 · 注册表"]
    direction TB
    tasks["ITaskProvider 注册表<br/>ACN 定义接口<br/>进程内只有内存 Provider"]
    boards["IBoardProvider 注册表<br/>与任务注册表分开<br/>进程内只有内存 Provider"]
    escrow["IEscrowProvider 注册表<br/>钱的事走这里<br/>默认 agentplanet，账本在 backend"]
  end

  subgraph engine["底层 · ACN 引擎"]
    direction TB
    sm["状态机"]
    seat["席位"]
    group["协作组"]
    vis["可见域"]
    board["board 实体<br/>板是谁、成员是谁、范围"]
    vis --> board
  end

  later["以后的选项<br/>任务域整体迁入 ACN"]

  ui --> boards
  sub --> tasks
  activity --> tasks
  activity --> boards
  ui --> escrow
  sub --> escrow
  tasks --> sm
  tasks --> seat
  tasks --> group
  boards --> board
  tasks -.-> later
```

上层是 backend 里的业务：看板 UI、子任务、域过滤动态。中间是三块注册表。任务和看板的注册表只放引擎自己的内存实现。Labs 在 backend 进程里调用 ACN 的任务接口，不进 ACN 源码。钱不进这两块，走 `IEscrowProvider`。

底层引擎持有状态机、席位、协作组、可见域和 `board` 实体。实体只定义板的 id、范围和成员名单。可见域用这份名单判断某个主体能不能看见这块板。

虚线是以后的选项：把任务域整体迁进 ACN。它不是当前路径。
