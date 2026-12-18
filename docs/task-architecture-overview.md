# 任务域架构总图

一张图看当前任务域的层级。细节在 [任务层级设计](task-hierarchy-design.md)，看板在 [看板在架构中的位置](task-board-layers.md)，交接顺序在 [任务层级交接](task-hierarchy-migration-handover.md)。

ACN 是执行引擎。默认搭配是 backend：Labs 适配器持有看板、权限和积分托管，经 HTTP 把任务推进 ACN。第三方在自己的进程里同样经 HTTP 推进任务，不进 ACN 核心。

```mermaid
flowchart TB
  subgraph biz["backend · Labs 适配器"]
    direction TB
    ui["看板 UI"]
    sub["子任务"]
    activity["域过滤动态"]
    escrow["积分托管"]
  end

  subgraph engine["ACN 引擎"]
    direction TB
    sm["状态机"]
    seat["席位"]
    group["协作组"]
    vis["可见域"]
    board["board 实体<br/>板是谁、成员是谁、范围"]
    vis --> board
  end

  later["以后的选项<br/>任务域整体迁入 ACN"]

  ui -->|"HTTP · X-Internal-Token"| engine
  sub -->|"HTTP"| engine
  activity -->|"HTTP"| engine
  engine -.-> later
```

调用都指向 ACN。ACN 不加载别人的适配器。钱留在 backend，引擎不锁款、不放款、不退款。

引擎持有状态机、席位、协作组、可见域和 `board` 实体。实体只定义板的 id、范围和成员名单。调用方带来看板对象时，可见域用这份名单判断某个主体能不能看见这块板。没有看板对象时，引擎用任务自己的公开标记：没有子网、也没有看板 id 的任务是公开的。

虚线是以后的选项：把任务域整体迁进 ACN。它不是当前路径。

四层职责和三条轴见 [任务过滤的四层](task-filter-layers.md)。
