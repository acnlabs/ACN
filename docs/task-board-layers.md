# 看板在架构中的位置

看板分三层。上层是 backend 里的业务。中间是两块彼此独立的注册表。底层是 ACN 引擎。调用只向下：上层调中间，中间调底层。引擎不认识上面两层。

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

  ui --> boards
  sub --> tasks
  activity --> tasks
  activity --> boards
  tasks --> sm
  tasks --> seat
  tasks --> group
  boards --> board
```

`board` 实体在引擎层只定义结构：板的 id、范围、成员名单。它不实现看板业务逻辑。

看板行留在 backend。引擎不回读这些行。引擎网络列表用任务自己的公开标记：没有子网、也没有看板 id 的任务是公开的。Labs 产品列表由 backend 先过滤，再按任务 id 读引擎。

有看板对象时，可见域在引擎层用 `board` 上的成员名单计算。
